import json
import os
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from .config import EFFORTS, GatewayError, atomic_private_file, canonical, digest, role_preferences, within
from .history import parse_allowed_paths

REPORT_KEYS = {"design_review", "code_review", "test_results", "run_report"}
MATERIAL_LIMIT = 256_000
SCHEMA_VERSION = 2

SCHEMA = """
CREATE TABLE IF NOT EXISTS batches (
 id TEXT PRIMARY KEY, project TEXT NOT NULL, root TEXT NOT NULL, name TEXT NOT NULL,
 roles TEXT NOT NULL, conversation TEXT, version INTEGER NOT NULL DEFAULT 0,
 spec_version INTEGER, approved INTEGER, scope_digest TEXT, approved_digest TEXT, UNIQUE(project, name));
CREATE TABLE IF NOT EXISTS materials (
 batch TEXT NOT NULL, version INTEGER NOT NULL, key TEXT NOT NULL, title TEXT NOT NULL,
 digest TEXT NOT NULL, deleted INTEGER NOT NULL, audience TEXT, wire_bytes INTEGER, PRIMARY KEY(batch, version));
CREATE INDEX IF NOT EXISTS material_keys ON materials(batch,key,version);
CREATE TABLE IF NOT EXISTS sessions (
 batch TEXT NOT NULL, role TEXT NOT NULL, id TEXT NOT NULL, profile TEXT NOT NULL,
 delivered INTEGER NOT NULL DEFAULT 0, active INTEGER NOT NULL DEFAULT 1,
 PRIMARY KEY(batch, role, id));
CREATE UNIQUE INDEX IF NOT EXISTS current_session ON sessions(batch, role) WHERE active=1;
CREATE TABLE IF NOT EXISTS runs (
 id TEXT PRIMARY KEY, batch TEXT NOT NULL, root TEXT NOT NULL, role TEXT NOT NULL,
 request TEXT NOT NULL, signature TEXT NOT NULL, version INTEGER NOT NULL, effective_role TEXT,
 status TEXT NOT NULL, writable INTEGER NOT NULL, owner TEXT NOT NULL,
 started REAL NOT NULL, heartbeat REAL NOT NULL,
 pid INTEGER, pgid INTEGER, process_start TEXT, session TEXT,
 activity TEXT, activity_at REAL, seq INTEGER NOT NULL DEFAULT 0, detach_until REAL,
 result TEXT, reason TEXT, before TEXT, after TEXT, diff_path TEXT, overlap TEXT, ended REAL, drift TEXT,
 UNIQUE(batch, request));
CREATE UNIQUE INDEX IF NOT EXISTS batch_claim ON runs(batch)
 WHERE ended IS NULL OR status='needs_reconciliation';
CREATE UNIQUE INDEX IF NOT EXISTS writer_claim ON runs(root)
 WHERE writable=1 AND (ended IS NULL OR status='needs_reconciliation');
CREATE TABLE IF NOT EXISTS events (
 run TEXT NOT NULL, seq INTEGER NOT NULL, message TEXT NOT NULL, at REAL NOT NULL,
 PRIMARY KEY(run, seq));
"""


class Store:
    def __init__(self, config, readonly=False):
        self.config = config
        self.path = config.state / "gateway.sqlite3"
        self.initialized = not readonly or os.path.lexists(self.path)
        if not self.initialized:
            self.db = sqlite3.connect(":memory:", isolation_level=None)
            self.db.row_factory = sqlite3.Row
            try:
                self.db.executescript(SCHEMA)
                self.db.execute("PRAGMA query_only=ON")
            except BaseException:
                self.db.close()
                raise
            return
        target = self.path.as_uri() + "?mode=ro" if readonly else self.path
        self.db = sqlite3.connect(target, uri=readonly, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        try:
            self.db.execute("PRAGMA busy_timeout=3000")
            version = self.db.execute("PRAGMA user_version").fetchone()[0]
            if version > SCHEMA_VERSION:
                raise GatewayError("状态库版本较新，请升级 Gateway")
            if readonly:
                if version < SCHEMA_VERSION:
                    raise GatewayError("请先用新版 Gateway 启动 serve，升级状态库")
            else:
                self.db.execute("PRAGMA journal_mode=WAL")
                self.db.executescript(SCHEMA)
                if version < SCHEMA_VERSION:
                    self._upgrade()
                self.path.chmod(0o600)
                (config.state / "materials").mkdir(mode=0o700, exist_ok=True)
                (config.state / "runs").mkdir(mode=0o700, exist_ok=True)
        except BaseException:
            self.db.close()
            raise

    def _upgrade(self):
        with self.write():
            if self.db.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION:
                return
            for table, fields in (("batches", {"scope_digest": "TEXT", "approved_digest": "TEXT"}),
                                  ("materials", {"audience": "TEXT", "wire_bytes": "INTEGER"}),
                                  ("runs", {"drift": "TEXT"})):
                existing = {row["name"] for row in self.db.execute(f"PRAGMA table_info({table})")}
                for key, column_type in fields.items():
                    if key not in existing:
                        self.db.execute(f"ALTER TABLE {table} ADD COLUMN {key} {column_type}")
            self.db.execute("UPDATE batches SET approved=NULL,approved_digest=NULL")
            batches = self.db.execute("SELECT id,version FROM batches WHERE spec_version IS NOT NULL").fetchall()
            for row in batches:
                packet = self.approval_packet(row["id"], row["version"])
                self.db.execute("UPDATE batches SET scope_digest=? WHERE id=?",
                                (packet["spec_digest"], row["id"]))
            self.db.execute(f"PRAGMA user_version={SCHEMA_VERSION}")

    @contextmanager
    def write(self):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self.db.rollback()
            raise
        else:
            self.db.commit()

    def one(self, query, args):
        row = self.db.execute(query, args).fetchone()
        return dict(row) if row is not None else None

    def batch(self, batch):
        if not self.initialized:
            raise GatewayError("状态库尚未初始化，请先在 AGY 中创建批次")
        result = self.one("SELECT * FROM batches WHERE id=?", (batch,))
        if result is None:
            raise GatewayError("批次不存在")
        return result

    def list_batches(self, project=None, limit=50, offset=0):
        if (project is not None and project not in self.config.projects) or not 1 <= limit <= 200 or offset < 0:
            raise GatewayError("项目或分页参数无效")
        rows = self.db.execute(
            """SELECT id,project,name,version,spec_version,approved FROM batches
               WHERE (? IS NULL OR project=?) ORDER BY project,name,id LIMIT ? OFFSET ?""",
            (project, project, limit + 1, offset)).fetchall()
        return {"batches": [dict(row) for row in rows[:limit]],
                "next_offset": offset + limit if len(rows) > limit else None}

    def open(self, project, name, conversation=None, create=True):
        if project not in self.config.projects or not name.strip():
            raise GatewayError("需要已登记的项目和非空批次名称")
        if not create:
            row = self.one("SELECT * FROM batches WHERE project=? AND name=?", (project, name.strip()))
            if not row:
                raise GatewayError("批次不存在，请用 list_batches 查找")
            return row
        with self.write():
            self.db.execute(
                """INSERT OR IGNORE INTO batches(id,project,root,name,roles,conversation)
                   VALUES(?,?,?,?,?,?)""",
                (uuid.uuid4().hex, project, self.config.projects[project], name.strip(),
                 canonical({name: role_preferences(role) for name, role in self.config.roles.items()}),
                 conversation),
            )
            return self.one("SELECT * FROM batches WHERE project=? AND name=?", (project, name.strip()))

    def _latest(self, batch, version):
        return [dict(row) for row in self.db.execute(
            """SELECT m.* FROM materials m JOIN
               (SELECT key,MAX(version) AS v FROM materials WHERE batch=? AND version<=?
                GROUP BY key) latest ON m.key=latest.key AND m.version=latest.v
               WHERE m.batch=? ORDER BY m.version""", (batch, version, batch))]

    def latest_material(self, batch, version, key):
        for row in self._latest(batch, version):
            if row["key"] == key:
                return None if row["deleted"] else self._body(row)
        return None

    def approval_packet(self, batch, version, *, bodies=False):
        rows = [row for row in self._latest(batch, version) if row["key"] not in REPORT_KEYS]
        spec = next((row for row in rows if row["key"] == "spec"), None)
        if not spec:
            return None
        entries = [{k: row[k] for k in ("key", "version", "title", "digest", "deleted")} for row in rows]
        packet = {"spec_version": spec["version"], "spec_title": spec["title"],
                  "spec_digest": digest(entries), "scope_version": max(e["version"] for e in entries)}
        if bodies:
            for entry in entries:
                entry["body"] = self._body(entry)
        return {**packet, "entries": entries}

    @staticmethod
    def write_approved(row):
        return (row["spec_version"] is not None and row["approved"] == row["spec_version"]
                and row["scope_digest"] is not None and row["scope_digest"] == row["approved_digest"])

    def _body(self, entry):
        if entry["deleted"]:
            return ""
        body = (self.config.state / "materials" / entry["digest"]).read_bytes().decode()
        if digest([entry["title"], body]) != entry["digest"]:
            raise GatewayError("材料校验失败，请核实本地状态")
        return body

    def _wire_entry(self, row):
        return {**{k: row[k] for k in ("key", "version", "title", "digest", "deleted")},
                "body": self._body(row)}

    @staticmethod
    def _visible(row, role):
        return row is not None and not row["deleted"] and (
            not row["audience"] or role is None or role in json.loads(row["audience"]))

    def _delta_entries(self, current, previous, delivered, role):
        for row in current:
            if row["version"] <= delivered:
                continue
            if self._visible(row, role):
                yield row, False
            elif delivered and self._visible(previous.get(row["key"]), role):
                # 角色退出收件范围时，不泄露新版材料的标题或摘要。
                yield {"key": row["key"], "version": row["version"], "deleted": 1, "body": ""}, True

    def save(self, batch, key, title, text, expected, deleted=False, audience=None):
        if key == "allowed_paths" and not deleted:
            parse_allowed_paths(text, strict=True)
        else:
            text = text.replace("\r\n", "\n").replace("\r", "\n")
        title = " ".join(title.split())
        if not key or len(key) > 80 or not title or len(title) > 160 or len(text.encode()) > 128_000:
            raise GatewayError("材料键、标题或正文超出限制")
        if key == "spec" and deleted:
            raise GatewayError("请保存新版定稿")
        if audience is not None and (key not in REPORT_KEYS or not audience or
                                     any(role not in self.config.roles for role in audience)):
            raise GatewayError("仅报告可指定有效的接收角色，约束材料会交付所有角色")
        checksum = digest([title, text])
        path = self.config.state / "materials" / checksum
        with self.write():
            current = self.batch(batch)
            if current["version"] != expected:
                raise GatewayError("材料版本已变化")
            version = expected + 1
            entry = {"version": version, "key": key, "title": title, "digest": checksum,
                     "deleted": int(deleted), "body": "" if deleted else text}
            encoded_size = len(canonical(entry).encode())
            self.db.execute(
                """INSERT INTO materials(batch,version,key,title,digest,deleted,audience,wire_bytes)
                   VALUES(?,?,?,?,?,?,?,?)""",
                (batch, version, key, title, checksum, int(deleted),
                 canonical(sorted(set(audience))) if audience else None, encoded_size))
            self._check_budget(batch, version)
            if not path.exists():
                atomic_private_file(path, text.encode())
            spec_version = version if key == "spec" else current["spec_version"]
            packet = self.approval_packet(batch, version) if spec_version is not None else None
            if key not in REPORT_KEYS:
                self.db.execute("""UPDATE batches SET version=?,spec_version=?,scope_digest=?,
                                   approved=NULL,approved_digest=NULL WHERE id=?""",
                                (version, spec_version, packet["spec_digest"] if packet else None, batch))
            else:
                self.db.execute("UPDATE batches SET version=? WHERE id=?", (version, batch))
        result = {"material_version": version}
        if packet:
            result.update({k: v for k, v in packet.items() if k != "entries"})
        return result

    def _check_budget(self, batch, version):
        latest = self._latest(batch, version)
        cursors = {(role, 0) for role in self.config.roles}
        cursors.update((r["role"], r["delivered"]) for r in self.db.execute(
            "SELECT role,delivered FROM sessions WHERE batch=? AND active=1", (batch,)))
        cursors.update((r["role"], r["version"]) for r in self.db.execute(
            "SELECT role,version FROM runs WHERE batch=? AND ended IS NULL", (batch,)))
        previous = {0: {}}
        old = None
        for role, delivered in cursors:
            if delivered not in previous:
                previous[delivered] = {r["key"]: r for r in self._latest(batch, delivered)}
            prior = previous[delivered]
            total = self._delta_size(batch, latest, prior, delivered, role)
            if total <= MATERIAL_LIMIT:
                continue
            # 旧库可能已超限。允许逐步缩减，直到每个角色都能接收完整材料。
            if old is None:
                old = self._latest(batch, version - 1)
            if total > self._delta_size(batch, old, prior, delivered, role):
                raise GatewayError(f"{role} 的材料总量超过 256 KB，请缩短正文、撤销条目或限定报告接收角色")

    def _delta_size(self, batch, latest, previous, delivered, role):
        total = 2
        for i, (entry, tombstone) in enumerate(self._delta_entries(latest, previous, delivered, role)):
            size = len(canonical(entry).encode()) if tombstone else entry["wire_bytes"]
            if size is None:  # 旧库首次使用时补齐元数据
                size = len(canonical(self._wire_entry(entry)).encode())
                entry["wire_bytes"] = size
                self.db.execute("UPDATE materials SET wire_bytes=? WHERE batch=? AND version=?",
                                (size, batch, entry["version"]))
            total += size + int(i > 0)
        return total

    def approve(self, batch, version, checksum, title, scope_version=None):
        with self.write():
            row = self.batch(batch)
            packet = self.approval_packet(batch, row["version"])
            if not packet or (packet["spec_version"], packet["spec_digest"], packet["spec_title"]) != (
                    version, checksum, title):
                raise GatewayError("定稿版本、标题或批准范围摘要不匹配")
            if scope_version is not None and packet["scope_version"] != scope_version:
                raise GatewayError("批准范围版本不匹配")
            self.db.execute("UPDATE batches SET approved=?,approved_digest=? WHERE id=?",
                            (version, checksum, batch))
        return {"batch_id": batch, "approved": version, "approved_digest": checksum}

    def material_delta(self, batch, version, delivered, role=None):
        if version == delivered:
            return []
        current = self._latest(batch, version)
        previous = {r["key"]: r for r in self._latest(batch, delivered)} if delivered else {}
        entries = [row if tombstone else self._wire_entry(row)
                   for row, tombstone in self._delta_entries(current, previous, delivered, role)]
        if len(canonical(entries).encode()) > MATERIAL_LIMIT:
            raise GatewayError("本轮材料超出 256 KB，请缩短交接正文")
        return entries

    def set_role_effort(self, batch, role, effort, expected):
        with self.write():
            row = self.batch(batch)
            roles = json.loads(row["roles"])
            if role not in roles or effort not in EFFORTS:
                raise GatewayError("角色或推理强度不可用")
            if roles[role]["effort"] != expected:
                raise GatewayError("角色配置已变化")
            if self.one("SELECT 1 FROM runs WHERE batch=? AND ended IS NULL", (batch,)):
                raise GatewayError("先结束当前运行，再修改批次配置")
            roles[role]["effort"] = effort
            self.db.execute("UPDATE batches SET roles=? WHERE id=?", (canonical(roles), batch))
        return {"batch_id": batch, "role": role, "effort": effort}

    def session(self, batch, role):
        return self.one("SELECT * FROM sessions WHERE batch=? AND role=? AND active=1", (batch, role))

    def run(self, run):
        if not self.initialized:
            raise GatewayError("状态库尚未初始化，暂无运行记录")
        row = self.one("SELECT * FROM runs WHERE id=?", (run,))
        if row is None:
            raise GatewayError("运行不存在")
        return row

    def replay(self, batch, request, signature, legacy_signature=None):
        existing = self.one("SELECT * FROM runs WHERE batch=? AND request=?", (batch, request))
        if existing and existing["signature"] not in (signature, legacy_signature):
            raise GatewayError("同一请求标识对应不同输入")
        return existing

    def claim(self, batch, role, request, signature, version, writable, owner, manual=False,
              expected_roles=None, effective_role=None, legacy_signature=None):
        with self.write():
            existing = self.replay(batch, request, signature, legacy_signature)
            if existing:
                return existing, False
            row = self.batch(batch)
            if version != row["version"]:
                raise GatewayError("请使用当前材料版本")
            if expected_roles is not None and row["roles"] != expected_roles:
                raise GatewayError("批次角色配置已变化，请重新派发")
            if writable and not manual and (not self.config.local_boundary_verified or
                                            not self.write_approved(row)):
                raise GatewayError("开发需要已验证的本地授权边界以及最新定稿批准")
            root = Path(row["root"])
            if self.config.projects.get(row["project"]) != str(root) or root.resolve() != root:
                raise GatewayError("项目路径或配置已变化")
            if within(self.config.state, root):
                raise GatewayError("状态目录位于项目内")
            is_agy = effective_role is not None and effective_role["runtime"] == "agy"
            if is_agy or writable:
                occupied = self.db.execute(
                    """SELECT DISTINCT root FROM runs WHERE (ended IS NULL OR status='needs_reconciliation')
                       AND ((? AND writable=1) OR (? AND json_extract(effective_role, '$.runtime')='agy'))""",
                    (is_agy, writable),
                )
                for record in occupied:
                    other = Path(record["root"])
                    if record["root"] == str(root) or (
                        other.is_dir() and (within(root, other) or within(other, root))
                    ):
                        raise GatewayError("批次或工作树已占用")
            run = uuid.uuid4().hex
            t = time.time()
            try:
                self.db.execute(
                    """INSERT INTO runs(id,batch,root,role,request,signature,version,status,writable,
                       owner,started,heartbeat,effective_role) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (run, batch, str(root), role, request, signature, version,
                     "manual_handoff" if manual else "running", int(writable), owner, t, t,
                     canonical(effective_role) if effective_role else None),
                )
            except sqlite3.IntegrityError as exc:
                raise GatewayError("批次或工作树已占用") from exc
            return self.run(run), True

    def update(self, run, owner, **fields):
        self.db.execute(
            "UPDATE runs SET " + ",".join(f"{key}=?" for key in fields) +
            " WHERE id=? AND owner=? AND ended IS NULL",
            (*fields.values(), run, owner),
        )

    def activity(self, run, owner, message):
        with self.write():
            seq = self.run(run)["seq"] + 1
            now = time.time()
            self.update(run, owner, seq=seq, heartbeat=now, activity=message, activity_at=now)
            self.db.execute("INSERT INTO events VALUES(?,?,?,?)", (run, seq, message, now))
            self.db.execute("DELETE FROM events WHERE run=? AND seq<=?", (run, seq - 64))

    def bind(self, run, owner, batch, role, identity, profile):
        with self.write():
            existing = self.session(batch, role)
            if existing and (existing["id"] != identity or existing["profile"] != profile):
                raise GatewayError("运行时返回了不同的原生会话或配置")
            self.db.execute(
                "INSERT OR IGNORE INTO sessions(batch,role,id,profile) VALUES(?,?,?,?)",
                (batch, role, identity, profile),
            )
            self.update(run, owner, session=identity)

    def view(self, run, after=0):
        row = self.run(run)
        events = [dict(e) for e in self.db.execute(
            "SELECT seq,message,at FROM events WHERE run=? AND seq>? ORDER BY seq LIMIT 64", (run, after)
        )]
        return {**row, "run_id": run, "request_id": row["request"], "events": events,
                "cursor_gap": bool(events and events[0]["seq"] > after + 1),
                "next_cursor": events[-1]["seq"] if events else after}
