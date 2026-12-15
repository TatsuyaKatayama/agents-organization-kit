"""ACP model configuration. A selected ID is not proof of the inference model."""

import asyncio
import re
import shlex
import subprocess
from pathlib import Path

from acp.exceptions import RequestError

from . import hosts, wsl
from .ledger import now
from .metering import BeforeSend


class ModelError(BeforeSend):
    pass


def validate(value):
    if not isinstance(value, str) or not re.fullmatch(
        r"[A-Za-z0-9][A-Za-z0-9._:/@+~-]{0,255}", value
    ):
        raise ModelError("モデルIDを確認してください。")


def option(response):
    if not isinstance(getattr(response, "config_options", None), list):
        return {}
    data = response.model_dump(by_alias=True, exclude_none=True)
    fields = [item for item in data.get("configOptions", []) if item.get("category") == "model"]
    if len(fields) > 1:
        raise ModelError("モデル選択欄が複数あります。")
    return fields[0] if fields else {}


def kiro_catalog(target):
    cmd = target.command
    offset = 4 if not target.remote and wsl.distribution(cmd) else 0
    if Path(cmd[offset]).name.lower() not in ("kiro-cli", "kiro-cli.exe") or cmd[
        offset + 1 : offset + 2
    ] != ["acp"]:
        return []
    args = [cmd[offset], "chat", "--list-models"]
    if target.remote:
        argv, _ = hosts.launch(target.remote, args, "probe")
        argv[-1] = "exec " + shlex.join(args)
    else:
        argv = [*cmd[:offset], *args]
    result = subprocess.run(
        argv, stdin=subprocess.DEVNULL, capture_output=True, timeout=20, check=True
    )
    return re.findall(r"(?m)^[ *]+([\w.:-]+)\s+[\d.]+x\s+credits\b", result.stdout.decode())


async def select(conn, info, session, client, target, *, listing=False, requested=None):
    if not listing:
        requested = target.model
    field = option(session)
    current = field.get("currentValue")
    choices = [
        v["value"]
        for group in field.get("options", [])
        for v in group.get("options", [group])
        if isinstance(v.get("value"), str)
    ]
    source = "acp" if field else None
    meta = getattr(info.agent_capabilities, "field_meta", None)
    kiro = meta.get("kiro") if isinstance(meta, dict) else None
    shared = isinstance(kiro, dict) and kiro.get("sharedModelPicker") is True
    if shared and (listing or requested is not None) and len(choices) < 2:
        try:
            more = await asyncio.to_thread(kiro_catalog, target)
        except (OSError, subprocess.SubprocessError) as exc:
            raise ModelError("KASモデル候補の取得に失敗しました。") from exc
        if more:
            choices = list(dict.fromkeys(more))
            source = "kiro-cli"
    record = {
        "requested": requested,
        "configured": current,
        "executed": None,
        "at": now(),
        "source": "acp" if field else None,
        "version": getattr(getattr(info, "agent_info", None), "version", None),
    }
    client.usage["model"] = record
    if requested is not None:
        validate(requested)
        if requested not in choices:
            raise ModelError("候補にないモデルです。deployment models で確認してください。")
        if requested != current:
            key = field.get("id", "model")
            try:
                res = await conn.set_config_option(
                    config_id=key, session_id=client.external_id, value=requested
                )
            except RequestError as exc:
                raise ModelError("モデルの設定が拒否されました。") from exc
            applied = option(res)
            current = applied.get("currentValue") if applied.get("id") == key else None
            record.update(configured=current, source="acp", at=now())
            if current != requested:
                raise ModelError("モデル設定を確認できません。")
    return {
        "deployment": target.name,
        "policy": target.model,
        "models": choices,
        "catalog": source,
        **record,
    }


def observe(client, update):
    record = client.usage.get("model")
    if not record or update.session_update != "config_option_update":
        return
    try:
        value = option(update).get("currentValue")
    except ModelError:
        value = None
    if value != record["configured"]:
        record.update(configured=value, at=now())
        if record["requested"] is not None and record["requested"] != value:
            record["mismatch"] = True


def list_models(org, deployment, model=None, draft=False, candidate=None):
    from .deployment import Deployment
    from .organization import Organization
    from .probes import probe

    if candidate:
        from .configuration import load_version
        from .ledger import read_only
        from .setup import _plan

        with read_only(org) as ledger:
            org = load_version(org.base, _plan(ledger, candidate)["config"])
    if draft:
        org = Organization.load(org.base, draft=True)
    target = Deployment.load(org, deployment)
    try:
        return asyncio.run(probe(target, "models", None, requested=model))
    except RequestError as exc:
        if exc.code == -32000 or "authentication" in str(exc).lower():
            raise ValueError("実行先でハーネスの認証が必要です。") from exc
        raise ValueError("ACPモデル一覧の取得を拒否されました。") from exc
    except (TimeoutError, EOFError, ConnectionError) as exc:
        raise ValueError("ACPモデル一覧を取得できません。") from exc
