"""独立从原生存档和动作回执校验两条工坊实机路径。"""
from decimal import Decimal
import json
from pathlib import Path
import sys
from zipfile import ZipFile

from .environment import read_json, sha256, write_json
from .saves import _archive_part, _MAX_GAMESTATE, _MAX_META, _ordinary_text, _read_meta
from .saves import _scalar, _scoped, _ScopeReader

TOLERANCE = Decimal(".001")


def saved_state(path, targets):
    with ZipFile(path) as archive:
        meta, version, mods, dlcs = _read_meta(_archive_part(archive, "meta", _MAX_META, required=True))
        reader = _ScopeReader(_ordinary_text(_archive_part(archive, "gamestate", _MAX_GAMESTATE, required=True)))
    fields = reader.fields({"date", "player", "campaign_id", "countries", "provinces"})
    info = {}
    for name in ("date", "player", "campaign_id"):
        a, b = _scalar(fields, name), _scalar(meta, name)
        if (a and b and a != b) or not (a or b):
            raise ValueError(f"{path.name} 的 {name} 不足或冲突")
        info[name] = a or b
    ming = _scoped(reader, fields["countries"], "MNG")
    treasury = _scalar({"treasury": _scoped(reader, ming, "treasury")}, "treasury")
    if treasury is None or info["player"] != "MNG" or not mods or not dlcs:
        raise ValueError(f"{path.name} 的大明国库或播放集证据不足")
    ledger = _scoped(reader, ming, "ledger")
    if len(ledger) != 1:
        raise ValueError(f"{path.name} 缺少唯一的国家账本")
    books = {name: [Decimal(amount) for amount in reader.items(_scoped(reader,ledger,name))]
             for name in ("income","expense")}
    if not all(books.values()):
        raise ValueError(f"{path.name} 缺少收入或支出明细")
    info.update(version=version,mods=mods,dlcs=dlcs,treasury=Decimal(treasury),ledger=books,provinces={})
    keys = {str(sign*ident) for ident in targets for sign in (-1,1)}
    matches = reader.fields(keys,fields["provinces"][0])
    for target in targets:
        rows=matches.get(str(-target),[])+matches.get(str(target),[])
        if len(rows)!=1:
            raise ValueError(f"{path.name} 中的省份 {target} 缺失或重复")
        province=reader.fields({"owner","building_construction"},rows[0])
        queues=[]
        names={"building","country","builder","cost","start_date","date","progress"}
        for block in province.get("building_construction",[]):
            data=reader.fields(names,block)
            queues.append({name:_scalar(data,name) for name in sorted(names)})
        info["provinces"][target]={"owner":_scalar(province,"owner"),"queues":queues}
    return info


def receipt_check(mode, run, record, states):
    result=record[mode]
    receipt=read_json(run/result["receipt"])
    province=result["province"]
    base, control, after = (states[key] for key in ("baseline","control",mode))
    cost=Decimal(receipt["cost"])
    before=base["provinces"][province]
    no_action=control["provinces"][province]
    construction=after["provinces"][province]
    queue=construction["queues"]
    commands=[item for item in receipt["commands"] if item["name"]=="building.build"]
    money_delta=control["treasury"]-after["treasury"]
    assert receipt["status"]=="passed"
    assert len(commands)==1 and commands[0]["args"]==["--province",str(province),"--building","workshop"]
    assert all(block["owner"]=="MNG" for block in (before,no_action,construction))
    assert not before["queues"] and not no_action["queues"] and len(queue)==1
    project=queue[0]
    assert project["builder"]=="MNG" and project["country"]=="MNG"
    assert project["building"] and Decimal(project["cost"])==cost
    assert project["start_date"]==base["date"] and after["date"]==control["date"]
    assert receipt["queue_after"]["building"]=="workshop"
    assert project["date"]==receipt["queue_after"]["finished"]
    assert abs(Decimal(receipt["treasury_before"])-base["treasury"])<=TOLERANCE
    assert abs(Decimal(receipt["treasury_before"])-Decimal(receipt["treasury_after"])-cost)<=TOLERANCE
    income_delta = sum(after["ledger"]["income"])-sum(control["ledger"]["income"])
    extra_expenses = [actual-zero for actual,zero in
                      zip(after["ledger"]["expense"],control["ledger"]["expense"],strict=True)
                      if actual!=zero]
    assert extra_expenses==[cost], f"{mode} 原生账本的新增支出 {extra_expenses} 与造价不符"
    assert money_delta == cost-income_delta, f"{mode} 国库差额无法由账本收入和造价解释"
    return {"province":province,"rationale":receipt["rationale"],"building":"workshop", "new_saved_queue":project,
            "cost":str(cost),"treasury_baseline":str(base["treasury"]),"treasury_after_command":receipt["treasury_after"],
            "treasury_same_date_control":str(control["treasury"]),"treasury_same_date_action":str(after["treasury"]),
            "same_date_delta":str(money_delta),"income_delta_vs_control":str(income_delta),
            "construction_expense_vs_control":str(extra_expenses[0]),
            "after_date":after["date"],"save":result["save"]}


def main():
    if not __debug__:
        raise RuntimeError("存档验收需要启用断言，请勿使用 -O")
    run = Path(sys.argv[1]).resolve(strict=True)
    record=read_json(run/"result.json")
    folder=run/"profile/save games"
    if record["case"]!="workshop-fixed-ai" or record["status"]!="passed":
        raise ValueError("工坊执行回执未完整通过")
    assert record["isolation_verified"] and not (run/"runtime").exists()
    assert record["shutdown"].get("exit_code") is not None
    assert not any(pid==record["pid"] for _,pid in record["host_observation"]["new_visible"])
    assert sha256(run/"protected-before.json")==sha256(run/"protected-after.json")
    modes=("fixed","ai","control")
    targets={record[mode]["province"] for mode in modes[:2]}
    descriptors={"baseline":record["baseline"],**{mode:record[mode]["save"] for mode in modes}}
    states={}
    for name,info in descriptors.items():
        file=folder/info["file"]
        assert file.parent==folder and sha256(file)==info["sha256"]
        states[name]=saved_state(file,targets)
    for key in ("player","version","mods","dlcs"):
        assert len({s[key] for s in states.values()})==1
    steps = [json.loads(line) for line in (run/"harmony-actions.jsonl").read_text(encoding="utf-8").splitlines()]
    tracked = [step for step in steps if step["action"] in {"menu.load","building.build"}]
    assert [step["action"] for step in tracked]==["menu.load","building.build","menu.load","building.build","menu.load"]
    loads = tracked[::2]
    sessions = [json.loads(step["stdout"]) for step in loads]
    assert all(step["exit_code"]==0 and step["arguments"]==
               ["--save",Path(record["baseline"]["file"]).stem] for step in loads)
    assert all(session["player"]=="MNG" and session["date"]==states["baseline"]["date"] and not session["observing"]
               for session in sessions)
    assert len({session["number"] for session in sessions})==3
    assert all(step["exit_code"]==0 and step["arguments"]==
               ["--province",str(record[mode]["province"]),"--building","workshop"]
               for mode,step in zip(modes[:2],tracked[1::2],strict=True))
    assert states["baseline"]["date"]==record["initial_state"]["date"]
    assert len({states[mode]["date"] for mode in modes})==1
    receipt={"status":"passed","runtime_reused_from":record["runtime_reused_from"],
             "campaign_ids":{mode:value["campaign_id"] for mode,value in states.items()},
             "same_baseline_loads":sessions,
             "initial_state":record["initial_state"],"baseline":descriptors["baseline"],"control":descriptors["control"],
             **{mode:receipt_check(mode,run,record,states) for mode in modes[:2]}}
    assert receipt["fixed"]["new_saved_queue"]["building"]==receipt["ai"]["new_saved_queue"]["building"]
    write_json(run/"workshop-acceptance.json",receipt)
    print(json.dumps(receipt,ensure_ascii=False))
    return 0


if __name__=="__main__":
    raise SystemExit(main())
