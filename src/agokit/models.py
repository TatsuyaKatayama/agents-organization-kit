"""ACP model configuration. A selected ID is not proof of the inference model."""

import asyncio
import re
import subprocess

from acp.exceptions import RequestError

from . import harness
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
    if harness.shared_picker(info) and (listing or requested is not None) and len(choices) < 2:
        try:
            more = await asyncio.to_thread(harness.kiro_catalog, target)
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
