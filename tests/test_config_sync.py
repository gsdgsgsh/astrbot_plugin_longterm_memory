"""配置同步自测：_conf_schema.json ↔ web.py 白名单 ↔ app.js CFG_FIELDS 三处必须一致。

这是 AGENTS.md「新增配置项 Checklist」的可执行版本——漏一处就红。
运行：python tests/test_config_sync.py
"""
import json
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCHEMA = os.path.join(ROOT, "_conf_schema.json")
WEB = os.path.join(ROOT, "web.py")
APP = os.path.join(ROOT, "pages", "memory", "app.js")
MAIN = os.path.join(ROOT, "main.py")
README = os.path.join(ROOT, "README.md")
CHANGELOG = os.path.join(ROOT, "changelog.md")
META = os.path.join(ROOT, "metadata.yaml")


def _read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def _web_block(src, name):
    match = re.search(name + r"\s*=\s*[\{\[]", src)
    assert match, f"web.py 中找不到 {name}"
    start = match.end()
    depth = 1
    i = start
    while i < len(src) and depth > 0:
        ch = src[i]
        if ch in "{[":
            depth += 1
        elif ch in "}]":
            depth -= 1
        i += 1
    return src[start:i - 1]


def _js_fields(src):
    fields = {}
    for m in re.finditer(r'\{\s*k:\s*"([a-z0-9_]+)"\s*,\s*t:\s*"([a-z]+)"', src):
        fields[m.group(1)] = m.group(2)
    return fields


def main():
    failed = 0

    def check(name, cond, detail=""):
        nonlocal failed
        if cond:
            print(f"  ok   {name}")
        else:
            failed += 1
            print(f"  FAIL {name} {detail}")

    schema = json.loads(_read(SCHEMA))
    schema_keys = set(schema)
    web_src = _read(WEB)
    allowed = set(re.findall(r'"([a-z0-9_]+)"', _web_block(web_src, "_ALLOWED_KEYS")))
    config_keys = set(re.findall(r'"([a-z0-9_]+)"', _web_block(web_src, "_CONFIG_KEYS")))
    int_keys = set(re.findall(r'"([a-z0-9_]+)"', _web_block(web_src, "_INT_KEYS")))
    float_keys = set(re.findall(r'"([a-z0-9_]+)"', _web_block(web_src, "_FLOAT_KEYS")))
    bool_keys = set(re.findall(r'"([a-z0-9_]+)"', _web_block(web_src, "_BOOL_KEYS")))
    tpl_keys = set(re.findall(r'"([a-z0-9_]+)"', _web_block(web_src, "_PROMPT_TEMPLATE_KEYS")))
    js_fields = _js_fields(_read(APP))

    check("schema 键数 = 72（45 旧 + 26 类脑 + 1 冲突）", len(schema_keys) == 72, len(schema_keys))
    check("web _CONFIG_KEYS == schema", config_keys == schema_keys,
          f"缺 {schema_keys - config_keys} / 多 {config_keys - schema_keys}")
    check("web _ALLOWED_KEYS == _CONFIG_KEYS", allowed == config_keys,
          f"缺 {config_keys - allowed} / 多 {allowed - config_keys}")
    check("前端 CFG_FIELDS == 后端 _CONFIG_KEYS", set(js_fields) == config_keys,
          f"缺 {config_keys - set(js_fields)} / 多 {set(js_fields) - config_keys}")
    check("类型集不越界", (int_keys | float_keys | bool_keys | tpl_keys) <= allowed)
    check("类型集互不重叠",
          not (int_keys & float_keys) and not (int_keys & bool_keys) and not (float_keys & bool_keys))
    check("int 键 = schema int",
          int_keys == {k for k, v in schema.items() if v.get("type") == "int"},
          int_keys ^ {k for k, v in schema.items() if v.get("type") == "int"})
    check("float 键 = schema float",
          float_keys == {k for k, v in schema.items() if v.get("type") == "float"})
    check("bool 键 = schema bool",
          bool_keys == {k for k, v in schema.items() if v.get("type") == "bool"})
    check("模板键 = schema text",
          tpl_keys == {k for k, v in schema.items() if v.get("type") == "text"})

    # 前端控件类型 ↔ schema 类型
    type_map = {"int": "int", "float": "float", "bool": "bool", "text": "text", "object": "json"}
    bad_js = []
    for key, js_t in js_fields.items():
        st = schema[key].get("type")
        if st == "string":
            ok = js_t in ("str", "select")
        else:
            ok = js_t == type_map.get(st)
        if not ok:
            bad_js.append(f"{key}: schema={st} js={js_t}")
    check("前端控件类型匹配 schema", not bad_js, bad_js)

    brain_keys = {k for k in schema_keys if k.startswith("brain_")}
    check("26 项 brain_* 配置", len(brain_keys) == 26, len(brain_keys))
    check("brain_* 全部出现在前端", brain_keys <= set(js_fields))
    check("brain_* 全部出现在 README",
          all(k in _read(README) for k in brain_keys))
    check("brain_* 全部出现在 changelog",
          all(k in _read(CHANGELOG) or k.split("_")[0] in _read(CHANGELOG) for k in brain_keys))
    check("遗忘模型枚举合法",
          schema["brain_forgetting_model"].get("options") == ["fsrs", "exp"]
          and '"fsrs", "exp"' in web_src)
    check("前端新增类脑分组", "🧬 类脑机制" in _read(APP) and "brain_" in _read(APP))
    check("/ltm_why 已注册命令集", '"/ltm_why"' in _read(MAIN))
    # 版本号从 metadata.yaml 读取，不写死——私有版与开源版版本号不同（2.10.0 / 1.0.1），
    # 写死会让另一份永远红。
    meta_match = re.search(r"(?m)^version:\s*(\S+)", _read(META))
    cur_ver = meta_match.group(1) if meta_match else ""
    check("metadata 有版本号", bool(cur_ver), cur_ver)
    check("README 标题含当前版本号", cur_ver and ("v" + cur_ver) in _read(README), cur_ver)
    check("changelog 含当前版本号",
          cur_ver and re.search(r"(?m)^#*\s*v?" + re.escape(cur_ver), _read(CHANGELOG)),
          cur_ver)

    print(f"\n{'全部通过' if not failed else f'{failed} 项失败'}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
