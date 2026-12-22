from pathlib import Path
import re

from app.main import app


def test_openapi_operations_match_contract_table():
    contract = (Path(__file__).resolve().parents[1] / "接口与数据合同.md").read_text(
        encoding="utf-8"
    )
    api_section = contract.split("## API 路径", 1)[1].split("\n## ", 1)[0]
    documented_rows = re.findall(
        r"^\|\s*([A-Z]+)\s*\|\s*`([^`]+)`", api_section, re.MULTILINE
    )
    documented = set(documented_rows)
    openapi = {
        (method.upper(), path)
        for path, operations in app.openapi()["paths"].items()
        if path.startswith("/api/v1/")
        for method in operations
        if method.lower() in {
            "get", "post", "put", "patch", "delete", "head", "options", "trace"
        }
    }

    assert len(documented_rows) == len(documented), "接口合同表包含重复方法/路径行。"
    assert documented == openapi, (
        f"合同与 OpenAPI 不一致：未记录={sorted(openapi - documented)}；"
        f"合同多余={sorted(documented - openapi)}"
    )


def test_openai_picker_matches_allowed_models_and_contract():
    from app.modules.assistant_provider import OPENAI_MODELS

    project = Path(__file__).resolve().parents[1]
    html = (project / "app/web/index.html").read_text(encoding="utf-8")
    options = html.split('<select id="assistant-openai-model">', 1)[1].split("</select>", 1)[0]
    assert re.findall(r'<option value="([^"]+)"', options) == list(OPENAI_MODELS)
    assert re.findall(r'<option value="([^"]+)" selected', options) == ["gpt-6-luna"]
    assert "astra" not in options.lower()
    contract = (project / "接口与数据合同.md").read_text(encoding="utf-8")
    assert all(f"`{model}`" in contract for model in OPENAI_MODELS)
