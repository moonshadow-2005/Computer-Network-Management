from datetime import datetime,timedelta,timezone
from dataclasses import replace
import threading,time
from app.core.db import Database
from app.core.network_inventory import registered_nodes
from app.core.config import Settings
from app.modules.discovery import store_inventory,latest_discoveries
from app.modules.machine_topology import machine_topology
from app.modules.fault_config import record_ping,record_interface_status,acknowledge_event
from app.service import CollectorService
NOW=datetime(2026,11,17,8,tzinfo=timezone.utc)
def ts(s=0):return (NOW+timedelta(seconds=s)).isoformat()
def database(path):
 d=Database(path/'graph.sqlite3');d.initialize();return d

def ping(d,device='r-0-1',loss=0,seconds=0,source='live'):
 return record_ping(d,device,'192.168.0.1',ts(seconds),{'query_status':'ok','packets_sent':2,'packets_received':0 if loss==100 else 2,'rtt_ms':None if loss==100 else 1,'loss_pct':loss,'error':None},3,source)

def inventory(d,seconds=0,source='live',oper='up'):
 with d.connect() as c:c.execute("""INSERT OR REPLACE INTO interfaces(interface_id,device_id,if_index,description,admin_status,oper_status,query_status,sampled_at,data_source) VALUES ('r-0-1:3','r-0-1',3,'ens4','up',?,'ok',?,?)""",(oper,ts(seconds),source))
 store_inventory(d,'r-0-1',ts(seconds),[{'interface_id':'r-0-1:3','if_index':3,'address':'192.168.0.1','mask':'255.255.255.0','network':'192.168.0.0/24'}],data_source=source)
def graph(d):return machine_topology(d,latest_discoveries(d),NOW)
def node(d,name='R1'):return next(n for n in graph(d)['nodes'] if n['node_id']==name)
def branch(d):return next(e for e in graph(d)['edges'] if e['source']=='R1' and e['network']=='192.168.0.0/24')

def test_identity_merges_roles_without_deleting_history(tmp_path):
 d=database(tmp_path);ping(d,'host-1');d.initialize();g=graph(d)
 assert g['machine_count']==11 and g['registered_address_count']==12
 assert node(d)['member_ids']==['r-0-1','host-1'] and node(d,'R6')['device_id']=='host-2'
 assert d.row('SELECT COUNT(*) n FROM ping_samples')['n']==1
 with d.connect() as c:c.execute("UPDATE devices SET address='192.0.2.7' WHERE device_id='host-1'")
 assert len(registered_nodes(d.rows('SELECT * FROM devices')))==12

def test_missing_sample_stale_future_never_green(tmp_path):
 d=database(tmp_path);assert node(d)['health']['state']=='unknown'
 for i,(offset,source) in enumerate([(0,'sample'),(-181,'live'),(1,'live')]):
  d=database(tmp_path/str(i));ping(d,seconds=offset,source=source);inventory(d,seconds=offset,source=source)
  assert node(d)['health']['state']=='unknown' and branch(d)['health']['state']=='unknown'

def test_risks_acknowledgement_port_failure_and_recovery(tmp_path):
 d=database(tmp_path);ping(d);inventory(d)
 assert node(d)['health']['state']=='healthy' and branch(d)['health']['state']=='healthy'
 with d.connect() as c:c.execute("INSERT INTO risks(device_id,rule_id,level,state,first_seen,last_seen,evidence,data_source) VALUES ('r-0-1','test','warning','acknowledged',?,?,'{}','live')",(ts(),ts()))
 assert node(d)['health']['state']=='healthy' and branch(d)['health']['state']=='healthy'
 assert node(d)['health']['risks'][0]['state']=='acknowledged'
 inventory(d,oper='down')
 for off in [-40,-20,0]:event=record_interface_status(d,'r-0-1:3','r-0-1',ts(off),'up','down','ok',3)
 acknowledge_event(d,event['active_event_id'])
 assert node(d)['health']['state']=='warning' and branch(d)['health']['state']=='critical'
 inventory(d);record_interface_status(d,'r-0-1:3','r-0-1',ts(),'up','up','ok',3)
 assert branch(d)['health']['state']=='healthy' and node(d)['health']['state']=='healthy'

def test_red_requires_three_recent_losses_without_snmp_contradiction(tmp_path):
 d=database(tmp_path);ping(d,loss=100,seconds=-40)
 assert node(d)['health']['state']=='unknown'
 for off in [-20,0]:ping(d,loss=100,seconds=off)
 assert node(d)['health']['state']=='critical'
 inventory(d);assert node(d)['health']['state']=='healthy'
 store_inventory(d,'r-0-1',ts(),[],'unavailable');assert node(d)['health']['state']=='unknown'
 # The absence of an address table does not contradict a fresh SNMP interface response.
 with d.connect() as c:c.execute("UPDATE interfaces SET query_status='unavailable'")
 assert node(d)['health']['state']=='critical'
 with d.connect() as c:c.execute("UPDATE ping_samples SET data_source='sample'")
 assert node(d)['health']['state']=='unknown'

def test_failed_inventory_does_not_resurrect_green_links(tmp_path):
 d=database(tmp_path);ping(d);inventory(d);assert branch(d)['health']['state']=='healthy'
 store_inventory(d,'r-0-1',ts(),[],'unavailable')
 assert branch(d)['health']['state']=='unknown' and node(d)['health']['state']=='healthy'

def test_ten_router_collection_is_bounded_and_test_roles_survive(tmp_path,monkeypatch):
 d=database(tmp_path);s=CollectorService(d,replace(Settings(),enable_live=True,snmp_community='test'))
 active=peak=0;seen=[];lock=threading.Lock()
 def router(client,device):
  nonlocal active,peak
  with lock:active+=1;peak=max(peak,active);seen.append(device['device_id'])
  time.sleep(.02)
  with lock:active-=1
  return {'status':'ok'}
 monkeypatch.setattr(s,'_router',router);monkeypatch.setattr(s,'_host',lambda d:{'status':'ok'});monkeypatch.setattr(s,'_local_interfaces',lambda d:None)
 result=s.run_once()
 assert result['state']=='succeeded' and len(result['details'])==12
 assert len(seen)==10 and 'host-2' in seen and 'host-3' in seen and 'host-1' not in seen and 1<peak<=4


def test_database_serializes_writers_but_keeps_readers_available(tmp_path):
    d=database(tmp_path);entered=threading.Event();release=threading.Event();second=threading.Event()
    def first():
        with d.connect() as c:
            c.execute("INSERT INTO metadata VALUES ('writer','pending')")
            entered.set();assert release.wait(3)
    def following():
        with d.connect() as c:
            second.set();c.execute("UPDATE metadata SET value='done' WHERE key='writer'")
    a=threading.Thread(target=first);a.start();assert entered.wait(2)
    b=threading.Thread(target=following);b.start()
    assert not second.wait(.05)
    assert d.row("SELECT value FROM metadata WHERE key='writer'") is None
    release.set();a.join(3);b.join(3)
    assert not a.is_alive() and not b.is_alive() and second.is_set()
    assert d.row("SELECT value FROM metadata WHERE key='writer'")['value']=='done'


def test_batched_measurements_share_transaction_and_roll_back_together(tmp_path):
    import pytest
    d=database(tmp_path)
    with pytest.raises(ValueError):
        with d.transaction():
            with d.connect() as c:c.execute("INSERT INTO metadata VALUES ('batch','visible')")
            assert d.row("SELECT value FROM metadata WHERE key='batch'")['value']=='visible'
            raise ValueError('abort batch')
    assert d.row("SELECT value FROM metadata WHERE key='batch'") is None
    with d.transaction():
        with d.connect() as c:c.execute("INSERT INTO metadata VALUES ('batch','committed')")
    assert d.row("SELECT value FROM metadata WHERE key='batch'")['value']=='committed'
