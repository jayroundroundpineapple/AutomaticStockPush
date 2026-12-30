"""Reproducible message plans and compare-and-swap progress for SQLite and PostgREST."""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path
from uuid import uuid4

from src.saas.crypto import decrypt_secret, encrypt_secret

SQLITE_DDL = Path(__file__).with_name("dispatch_schema.sql").read_text(encoding="utf-8")
MANIFESTS = "dispatch_manifests"
CHECKPOINTS = "dispatch_checkpoints"


MAX_CLAIMS = 3  # One call per claim, plus at most one explicit throttling retry per call.
TERMINAL = {"accepted", "cancelled"}

# The old store kept one status/code, not individual HTTP attempts. Only allow
# replays of documented rejections; a timeout could be recorded as "failed".
LEGACY_REJECTION_CODES = {
    "400", "401", "403", "404", "405", "410", "413", "415", "422", "429",
    "45009", "45011", "130101", "9499", "93000",
}


def _legacy_replayable(row, mode):
    if mode == "intraday":
        # One signal status represented ALL fragments sent for a group of up to
        # six signals. Even a 429 may coexist with successful sibling fragments.
        return row["status"] == "retry" and row.get("code") == "overflow"
    return row["status"] in {"failed", "retry"} and str(row.get("code")) in LEGACY_REJECTION_CODES


def _review_prior_plan(doc, mode, legacy):
    """Quarantine eligible work created by earlier journal code before recovery."""
    if doc.get("legacy_reviewed"):
        return False
    if mode == "intraday":
        # The first journal version skipped accepted/sending signals outright.
        # It did not keep each group's signal IDs, so we cannot subdivide its
        # existing pending groups when an ambiguous signal had been admitted.
        known = set(doc["seen"])
        blocked = any(r["part_hash"] in known and r["status"] not in {"accepted", "sending"}
                      and not _legacy_replayable(r, mode) for r in legacy)
    else:
        blocked = any(not _legacy_replayable(r, mode) for r in legacy)
    if blocked:
        for group in doc["groups"]:
            for part in group:
                if part["status"] in {"pending", "retry", "failed"}:
                    part.update(status="unknown", code="legacy-batch-needs-review")
    doc["legacy_reviewed"] = True
    return True


class DeliveryCancelled(Exception):
    """Raised before a network submission when the original authorization has lapsed."""


class Journal:
    """All updates compare a revision. A lost response never grants a second send right."""

    def __init__(self, store):
        self.store = store

    def rows(self, table, filters):
        if hasattr(self.store, "_session"):
            where = " AND ".join(f"{k}=?" for k in filters)
            with self.store._session() as conn:
                return [dict(row) for row in conn.execute(f"SELECT * FROM {table} WHERE {where}", tuple(filters.values()))]
        query = {k: f"eq.{v}" for k, v in filters.items()}
        if table == MANIFESTS and "market" not in filters:
            return [r for market in ("cn", "us", "dca")
                    for r in self.rows(table, {**filters, "market": market})]
        column = {MANIFESTS: "batch_id", CHECKPOINTS: "slot", "delivery_logs": "id"}.get(table)
        if not column or column in filters:
            return self.store._request("GET", table, query=query)
        return self._all_pages(table, query, column)

    def _all_pages(self, table, query, column):
        """The service may cap a page below our requested limit. Each scope fixes the other key fields."""
        rows, visited = [], set()
        cursor = {}
        while True:
            page = self.store._request("GET", table, query={
                **query, **cursor, "limit": "200", "order": column + ".asc"})
            if not page:
                return rows
            for row in page:
                key = row[column]
                if key in visited:
                    raise RuntimeError("投递记录分页重复，请核对后重试")
                visited.add(key)
                rows.append(row)
            cursor = {column: "gt." + str(page[-1][column])}

    def change(self, table, key, prev, data):
        updates = dict(data, version=prev + 1)
        filters = dict(key, version=prev)
        if hasattr(self.store, "_session"):
            with self.store._session(immediate=True) as conn:
                if prev == 0:
                    fields = dict(key, **updates)
                    cols = ",".join(fields)
                    marks = ",".join("?" for _ in fields)
                    sql = f"INSERT INTO {table} ({cols}) VALUES ({marks}) ON CONFLICT DO NOTHING"
                    cur = conn.execute(sql, tuple(fields.values()))
                else:
                    setters = ",".join(f"{k}=?" for k in updates)
                    where = " AND ".join(f"{k}=?" for k in filters)
                    cur = conn.execute(f"UPDATE {table} SET {setters} WHERE {where}", (*updates.values(), *filters.values()))
                return cur.rowcount == 1
        if prev == 0:
            rows = self.store._request("POST", table, query={"on_conflict": ",".join(key)},
                                       payload=dict(key, **updates), prefer="resolution=ignore-duplicates,return=representation")
        else:
            rows = self.store._request("PATCH", table, query={k: f"eq.{v}" for k,v in filters.items()},
                                       payload=updates, prefer="return=representation")
        return len(rows) == 1

    def previous(self, scope, slot):
        rows = self.rows(CHECKPOINTS, {"scope": scope, "slot": slot})
        return (rows[0]["version"], json.loads(rows[0]["document"])) if rows else (0, {})

    def save_checkpoint(self, scope, slot, version, document):
        return self.change(CHECKPOINTS, {"scope": scope, "slot": slot}, version,
                           {"document": json.dumps(document, ensure_ascii=False)})

    def transform(self, key, mode, now, edit):
        """Repeat a pure transformation on revision conflict. Return after the write is durable."""
        for _ in range(100):
            rows = self.rows(MANIFESTS, key)
            row = rows[0] if rows else None
            doc = json.loads(decrypt_secret(row["document"], self.store.secret_key)) if row else {"seen": [], "groups": []}
            changed, result = edit(doc)
            if not changed:
                return result
            pending = any(p["status"] not in TERMINAL for g in doc["groups"] for p in g)
            stamp = now.isoformat(timespec="seconds")
            updates = dict(document=encrypt_secret(json.dumps(doc, ensure_ascii=False), self.store.secret_key),
                           unfinished=int(pending), updated_at=stamp)
            if not row:
                updates.update(mode=mode, created_at=stamp)
            if self.change(MANIFESTS, key, row["version"] if row else 0, updates):
                return result
        raise RuntimeError("delivery journal busy")

    def legacy(self, key):
        return self.rows("delivery_logs", key)

    def legacy_period_sent(self, period_batch):
        # Old 13F wave IDs differ from new ones. Include ambiguous legacy
        # receipts when the caller checks whether reconstructing a wave is safe.
        if hasattr(self.store, "_session"):
            with self.store._session() as conn:
                rows = conn.execute("SELECT status,code FROM delivery_logs WHERE market='us' "
                                    "AND (batch_id=? OR batch_id LIKE ?)", (period_batch, period_batch + ":%"))
                return any(not _legacy_replayable(dict(r), "13f") for r in rows)
        query = {"select":"id,status,code","market":"eq.us",
                 "or": f"(batch_id.eq.{period_batch},batch_id.like.{period_batch}:*)"}
        return any(not _legacy_replayable(r, "13f") for r in self._all_pages("delivery_logs", query, "id"))

    def cancelled_counts(self, key):
        rows = self.rows(MANIFESTS, key)
        if not rows or rows[0]["unfinished"]:
            return {}
        doc = json.loads(decrypt_secret(rows[0]["document"],self.store.secret_key))
        reasons = [part["code"] for group in doc["groups"] for part in group if part["status"]=="cancelled"]
        return {"cancelled_parts": len(reasons), "exhausted_parts": reasons.count("attempts-exhausted")}

    def register(self, key, mode, now, candidates, render, channel, legacy, scope=None):
        """Freeze each notification's text, part boundaries and source IDs before sending."""
        def edit(doc):
            reviewed = _review_prior_plan(doc, mode, legacy)
            guards = doc.setdefault("scopes", [None] * len(doc["groups"]))
            known = set(doc["seen"])
            fresh = [(k, v) for k, v in candidates if k not in known]
            if not fresh:
                return reviewed, len(candidates)
            blocked = {r["part_hash"]: r["status"] for r in legacy if not _legacy_replayable(r, mode)}
            if mode == "intraday":
                quarantine = [k for k, _ in fresh if k in blocked and blocked[k] != "accepted"]
                eligible = [(k, v) for k, v in fresh if k not in blocked]
            else:
                # Historic digest text and part boundaries were never frozen.
                quarantine = sorted(blocked)
                eligible = [] if blocked else fresh
            if quarantine:
                # Intraday evidence is per signal. For digests only the entire
                # batch can be reconciled because its old boundaries aren't available.
                references = [[k] for k in quarantine] if mode == "intraday" else [quarantine]
                doc["groups"].append([{"status": "unknown", "code": "legacy-batch-needs-review",
                                       "legacy_parts": ids, "title": "", "body": ""} for ids in references])
                guards.append(None)
            chunk_size = 6 if mode == "intraday" else max(1, len(eligible))
            for start in range(0, len(eligible), chunk_size):
                entries = eligible[start:start + chunk_size]
                parts = [{"title": t, "body": b, "status":"pending", "code":""} for t,b in render([v for _,v in entries])]
                if parts:
                    doc["groups"].append(parts)
                    guards.append(scope([v for _,v in entries]) if scope else None)
            doc["seen"].extend(k for k,_ in fresh)
            doc.setdefault("channel", channel)
            return True, len(candidates) - len(fresh)
        return self.transform(key, mode, now, edit)

    def send(self, key, mode, now, channel, sender, one_group=False, authorize=None, clock=None, audit_only=False):
        """Recheck the live subscription before every claim and before the network call."""
        attempted = set()
        chosen_group = None
        counts = dict(sent_parts=0, failed_parts=0, unknown_parts=0, pending_parts=0, cancelled_parts=0)
        clock = clock or (lambda: now)

        def reason(doc, part, guard, at):
            if authorize:
                denied = authorize(guard, at)
                if denied:
                    return denied
            elif doc.get("channel") != channel:
                return "destination-changed"
            if part.get("attempts", 0) >= MAX_CLAIMS:
                return "attempts-exhausted"
            return ""

        while True:
            at = clock()

            def claim(doc):
                changed = False
                if doc["groups"] and not doc.get("legacy_reviewed"):
                    changed = _review_prior_plan(doc, mode, self.legacy(key))
                outstanding = dict(unknown_parts=0, pending_parts=0, cancelled_parts=0)
                guards = doc.get("scopes", [])
                for i, group in enumerate(doc["groups"]):
                    guard = guards[i] if i < len(guards) else None
                    for j, part in enumerate(group):
                        state = part["status"]
                        if state == "sending" and at - datetime.fromisoformat(part["started"]) >= timedelta(minutes=10):
                            part.update(status="unknown", code="interrupted-before-receipt")
                            changed = True
                            state = "unknown"
                        if state in TERMINAL or (i, j) in attempted:
                            continue
                        if state in {"unknown", "sending"}:
                            outstanding["unknown_parts" if state == "unknown" else "pending_parts"] += 1
                            continue
                        denied = reason(doc, part, guard, at)
                        if denied:
                            part.update(status="cancelled", code=denied, finished=at.isoformat())
                            outstanding["cancelled_parts"] += 1
                            changed = True
                            continue
                        if audit_only:
                            continue
                        if one_group and chosen_group is not None and chosen_group != i:
                            outstanding["pending_parts"] += 1
                            continue
                        token = uuid4().hex
                        part.update(status="sending", token=token, started=at.isoformat(),
                                    attempts=part.get("attempts", 0) + 1)
                        return True, ((i, j, token, part["title"], part["body"], guard), outstanding)
                return changed, (None, outstanding)

            work, outstanding = self.transform(key, mode, at, claim)
            counts["cancelled_parts"] += outstanding["cancelled_parts"]
            if work is None:
                counts["unknown_parts"] += outstanding["unknown_parts"]
                counts["pending_parts"] += outstanding["pending_parts"]
                return counts
            i, j, token, title, body, guard = work
            attempted.add((i, j))
            chosen_group = i

            def assert_authorized():
                denied = authorize(guard, clock()) if authorize else ""
                if authorize and not denied:
                    # A revoke followed by a regrant during a throttle wait must not revive this claim.
                    rows = self.rows(MANIFESTS, key)
                    if not rows:
                        raise DeliveryCancelled("subscriber-removed")
                    stored = json.loads(decrypt_secret(rows[0]["document"], self.store.secret_key))
                    current = stored["groups"][i][j]
                    if current.get("token") != token or current["status"] != "sending":
                        raise DeliveryCancelled("claim-no-longer-active")
                    denied = current.get("revoked_reason", "")
                if denied:
                    raise DeliveryCancelled(denied)

            try:
                assert_authorized()
                receipt = sender(title, body, assert_authorized) if authorize else sender(title, body)
                status = receipt.status if receipt.status in {"accepted", "retry", "failed"} else "unknown"
                code = receipt.code
            except DeliveryCancelled as exc:
                status, code = "cancelled", str(exc)
            except Exception as exc:
                status, code = "unknown", type(exc).__name__

            def finish(doc):
                part = doc["groups"][i][j]
                if part.get("token") != token:
                    return False, None
                final = "cancelled" if status in {"retry", "failed"} and part["attempts"] >= MAX_CLAIMS else status
                part.update(status=final, code="attempts-exhausted" if final != status else code,
                            finished=clock().isoformat(), last_receipt=code)
                return True, final

            final = self.transform(key, mode, clock(), finish)
            if final is None:
                raise RuntimeError("delivery claim changed during send")
            counts[{"accepted":"sent_parts", "unknown":"unknown_parts",
                    "cancelled":"cancelled_parts"}.get(final, "failed_parts")] += 1

    def revoke_invalidated(self, user, now):
        """Evaluate only this subscriber's open plans on an authorization transition."""
        from src.saas.delivery_scope import cancellation_reason
        from src.saas.dispatcher import build_target_for_user, target_identity

        target = build_target_for_user(user)
        destination = target_identity(target) if target else None
        for row in self.rows(MANIFESTS, {"user_id": user.id, "unfinished": 1}):
            key = {name: row[name] for name in ("user_id", "market", "batch_id")}

            def revoke(doc):
                changed = False
                guards = doc.get("scopes", [])
                for i, group in enumerate(doc["groups"]):
                    scope = guards[i] if i < len(guards) else None
                    reason = cancellation_reason(scope, user, destination, now)
                    if not reason:
                        continue
                    for part in group:
                        if part["status"] == "sending":
                            if not part.get("revoked_reason"):
                                part["revoked_reason"] = reason
                                changed = True
                        elif part["status"] not in TERMINAL and part["status"] != "unknown":
                            part.update(status="cancelled", code=reason, finished=now.isoformat())
                            changed = True
                return changed, None

            self.transform(key, row["mode"], now, revoke)

    def pending_users(self, market, mode):
        if hasattr(self.store, "_session"):
            with self.store._session() as conn:
                return {r[0] for r in conn.execute(
                    "SELECT DISTINCT user_id FROM dispatch_manifests WHERE market=? AND mode=? AND unfinished=1",
                    (market, mode))}
        ids = set()
        last = 0
        while True:
            rows = self.store._request("GET", MANIFESTS, query={
                "select":"user_id", "market":f"eq.{market}", "mode":f"eq.{mode}",
                "unfinished":"eq.1", "user_id":f"gt.{last}", "order":"user_id.asc", "limit":"200"})
            if not rows:
                return ids
            ids.update(r["user_id"] for r in rows)
            last = rows[-1]["user_id"]

    def recent(self, user_id=None, limit=20):
        limit = min(200, max(1, int(limit)))
        if hasattr(self.store, "_session"):
            where = " WHERE user_id=?" if user_id is not None else ""
            params = (user_id,limit) if user_id is not None else (limit,)
            with self.store._session() as conn:
                rows = [dict(r) for r in conn.execute("SELECT * FROM dispatch_manifests"+where+" ORDER BY updated_at DESC LIMIT ?",params)]
        else:
            query = {"order":"updated_at.desc","limit":str(limit)}
            if user_id is not None:
                query["user_id"] = f"eq.{user_id}"
            rows = self.store._request("GET", MANIFESTS, query=query)
        out = []
        for row in rows:
            doc = json.loads(decrypt_secret(row["document"],self.store.secret_key))
            for i,group in enumerate(doc["groups"]):
                for j,part in enumerate(group):
                    out.append(dict(user_id=row["user_id"],batch_id=row["batch_id"],market=row["market"],
                                    part_hash=f"v2:{i+1}:{j+1}",status=part["status"],code=part["code"],
                                    updated_at=part.get("finished") or part.get("started") or row["created_at"]))
        return sorted(out,key=lambda p:p["updated_at"],reverse=True)[:limit]

    def session_deliveries(self, user_id, market, start, end):
        filters = dict(user_id=user_id,market=market)
        found = []
        for table in ("delivery_logs", MANIFESTS):
            if hasattr(self.store, "_session"):
                with self.store._session() as conn:
                    rows = [dict(r) for r in conn.execute(
                        f"SELECT * FROM {table} WHERE user_id=? AND market=? AND created_at>=? AND created_at<=?",
                        (user_id,market,start,end))]
            else:
                query = {k:f"eq.{v}" for k,v in filters.items()}
                query["and"] = f"(created_at.gte.{start},created_at.lte.{end})"
                rows = self._all_pages(table, query, "batch_id" if table == MANIFESTS else "id")
            for r in rows:
                if table == MANIFESTS:
                    doc = json.loads(decrypt_secret(r["document"], self.store.secret_key))
                    statuses = {p["status"] for g in doc["groups"] for p in g}
                else:
                    statuses = {r["status"]}
                found.append((r["batch_id"], statuses))
        return found

    def resolve(self, key, group, fragment, outcome, now):
        """Record an operator-verified outcome. This method never contacts a sender."""
        if outcome not in {"accepted","retry"} or group<1 or fragment<1:
            raise ValueError("expected a positive group/part and accepted or retry")
        def edit(doc):
            try:
                part=doc["groups"][group-1][fragment-1]
            except IndexError:
                raise ValueError("fragment not found") from None
            if part["status"]!="unknown":
                raise ValueError("only unknown fragments require manual confirmation")
            if outcome == "retry" and part["code"] == "legacy-batch-needs-review" and not part.get("body"):
                raise ValueError("legacy delivery has no immutable message to retry")
            part.pop("token",None)
            part.update(status=outcome,code="operator-verified",finished=now.isoformat())
            return True,None
        self.transform(key,"",now,edit)


def main(argv=None):
    """Reconcile only after checking the external platform's receipt."""
    import argparse
    from datetime import timezone
    from src.saas.store import SqliteSaasStore, open_saas_store

    parser=argparse.ArgumentParser(description="核对 SaaS 待核实分片（不发送消息）")
    parser.add_argument("--db",help="SQLite 文件路径；默认使用当前环境配置的存储")
    parser.add_argument("--user-id",type=int,required=True)
    parser.add_argument("--market",required=True,choices=("cn","us","dca"))
    parser.add_argument("--batch",required=True)
    parser.add_argument("--group",required=True,type=int)
    parser.add_argument("--part",required=True,type=int)
    parser.add_argument("--outcome",choices=("accepted","retry"),required=True,
                        help="已从平台核实受理选 accepted，已核实未受理且允许重试选 retry")
    args=parser.parse_args(argv)
    store=SqliteSaasStore(args.db) if args.db else open_saas_store()
    Journal(store).resolve(dict(user_id=args.user_id,market=args.market,batch_id=args.batch),
                           args.group,args.part,args.outcome,datetime.now(timezone.utc))
    return 0


if __name__=="__main__":
    raise SystemExit(main())
