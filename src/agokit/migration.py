"""Upgrade the original local ledger in the first writer's transaction."""

import sqlite3

VERSION = 16

UPGRADE = """
ALTER TABLE jobs ADD COLUMN root INTEGER REFERENCES jobs;
ALTER TABLE jobs ADD COLUMN parent_attempt INTEGER;
ALTER TABLE jobs ADD COLUMN current_attempt INTEGER NOT NULL DEFAULT 1;
ALTER TABLE jobs ADD COLUMN revision INTEGER NOT NULL DEFAULT 0;
ALTER TABLE approvals ADD COLUMN attempt INTEGER NOT NULL DEFAULT 1;
ALTER TABLE decisions ADD COLUMN attempt INTEGER NOT NULL DEFAULT 1;
ALTER TABLE job_sessions ADD COLUMN attempt INTEGER NOT NULL DEFAULT 1;
DROP INDEX active_approval;
CREATE UNIQUE INDEX active_approval ON approvals(job,attempt,operation,target)
    WHERE state IN ('pending','approved');

CREATE TABLE attempts (
    job INTEGER REFERENCES jobs, attempt INTEGER, request_id TEXT NOT NULL UNIQUE,
    agent TEXT NOT NULL, state TEXT NOT NULL, checkpoint TEXT,
    remaining_ms INTEGER, call_path TEXT NOT NULL DEFAULT '[]',
    counters TEXT NOT NULL DEFAULT '{}', stop_requested INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL, PRIMARY KEY(job,attempt)
);
CREATE TABLE snapshots (
    job INTEGER, attempt INTEGER, refs TEXT NOT NULL, captured_at TEXT,
    PRIMARY KEY(job,attempt), FOREIGN KEY(job,attempt) REFERENCES attempts
);
CREATE TABLE invalid_versions (
    kind TEXT, object_id TEXT, version TEXT, reason TEXT NOT NULL, at TEXT NOT NULL,
    PRIMARY KEY(kind,object_id,version)
);
CREATE TABLE waits (
    id INTEGER PRIMARY KEY, job INTEGER, attempt INTEGER, reason TEXT NOT NULL,
    target TEXT NOT NULL, required INTEGER NOT NULL, started_at TEXT NOT NULL,
    resolved_at TEXT, outcome TEXT, FOREIGN KEY(job,attempt) REFERENCES attempts
);
CREATE UNIQUE INDEX active_wait ON waits(job,attempt,reason,target) WHERE resolved_at IS NULL;
CREATE TABLE job_commands (
    job INTEGER, attempt INTEGER, command_id TEXT, digest TEXT NOT NULL, result TEXT NOT NULL,
    PRIMARY KEY(job,attempt,command_id), FOREIGN KEY(job,attempt) REFERENCES attempts
);
WITH RECURSIVE roots(id,root) AS (
    SELECT id,id FROM jobs WHERE parent IS NULL
    UNION ALL SELECT j.id,r.root FROM jobs j JOIN roots r ON r.id=j.parent
)
UPDATE jobs SET root=(SELECT root FROM roots WHERE roots.id=jobs.id),
    parent_attempt=CASE WHEN parent IS NOT NULL THEN 1 END;
UPDATE jobs SET state='unknown' WHERE id IN (
    SELECT a.job FROM approvals a JOIN approval_uses u ON a.id=u.approval WHERE u.state='unknown'
);
INSERT INTO attempts(job,attempt,request_id,agent,state,created_at)
    SELECT j.id,1,'legacy-'||j.id,
        COALESCE((SELECT s.agent FROM events e JOIN sessions s ON s.id=e.session
                  WHERE e.job=j.id ORDER BY e.id LIMIT 1),''),
        CASE WHEN j.state='approval' THEN 'waiting' ELSE j.state END,j.created_at FROM jobs j;
INSERT INTO snapshots SELECT id,1,'[]',NULL FROM jobs;
INSERT INTO waits(job,attempt,reason,target,required,started_at)
    SELECT id,1,'approval','workflow',1,updated_at FROM jobs WHERE state='approval';

ALTER TABLE events RENAME TO original_events;
CREATE TABLE events (
    id INTEGER PRIMARY KEY AUTOINCREMENT, job INTEGER NOT NULL, attempt INTEGER NOT NULL,
    session INTEGER, actor TEXT NOT NULL, kind TEXT NOT NULL, previous_state TEXT,
    state TEXT NOT NULL, note TEXT, artifact TEXT, at TEXT NOT NULL,
    cause INTEGER REFERENCES events(id), revision INTEGER NOT NULL,
    reasons TEXT NOT NULL DEFAULT '[]', stop_requested INTEGER NOT NULL DEFAULT 0,
    FOREIGN KEY(job,session) REFERENCES job_sessions, FOREIGN KEY(job,attempt) REFERENCES attempts
);
INSERT INTO events(id,job,attempt,session,actor,kind,previous_state,state,note,artifact,at,revision)
    SELECT e.id,e.job,1,e.session,s.agent,e.kind,
           LAG(e.state) OVER (PARTITION BY e.job ORDER BY e.id),e.state,e.note,e.artifact,e.at,
           ROW_NUMBER() OVER (PARTITION BY e.job ORDER BY e.id)
    FROM original_events e JOIN sessions s ON s.id=e.session ORDER BY e.id;
DROP TABLE original_events;
UPDATE events SET state='waiting', reasons='["approval"]' WHERE state='approval';
UPDATE events SET previous_state='waiting' WHERE previous_state='approval';
CREATE INDEX events_by_job ON events(job,attempt,id);
CREATE INDEX events_by_session ON events(session);
UPDATE jobs SET revision=(SELECT count(*) FROM events WHERE events.job=jobs.id);
"""


STEPS = {
    16: """
CREATE TABLE machine_checks (
 name TEXT PRIMARY KEY, generation INTEGER NOT NULL, path TEXT NOT NULL,
 binary TEXT NOT NULL, at TEXT NOT NULL, error TEXT
);
""",
    15: """
CREATE TABLE allocations(project TEXT REFERENCES projects,policy INTEGER REFERENCES budget_limits,total TEXT,adoption INTEGER REFERENCES adoptions,PRIMARY KEY(project,policy));
CREATE TABLE quota_reports(id INTEGER PRIMARY KEY,contract TEXT,observed TEXT,expires TEXT,windows TEXT,actor TEXT,evidence TEXT);
""",
    14: """
CREATE TABLE acp_budgets(id INTEGER PRIMARY KEY,deployment TEXT,contract TEXT,send INTEGER,receive INTEGER,credits TEXT,tokens TEXT,actor TEXT,reason TEXT,at TEXT);
""",
    13: """
CREATE TABLE budget_limits(id INTEGER PRIMARY KEY,contract TEXT,unit TEXT,scope TEXT,subject TEXT,start TEXT,end TEXT,soft TEXT,normal TEXT,hard TEXT,actor TEXT,reason TEXT, UNIQUE(contract,unit,scope,subject,start,end));
CREATE TABLE budget_grants(id INTEGER PRIMARY KEY,policy INTEGER REFERENCES budget_limits,amount TEXT,expires TEXT,actor TEXT,reason TEXT,at TEXT,revoked TEXT,revoke_actor TEXT,revoke_reason TEXT);
CREATE TABLE spending(id TEXT PRIMARY KEY,contract TEXT,project TEXT,team TEXT,at TEXT,details TEXT,state TEXT,actual TEXT,source TEXT,closed TEXT);
CREATE INDEX spending_by_contract ON spending(contract,at);
CREATE TABLE budget_teams(project TEXT PRIMARY KEY,team TEXT,actor TEXT,reason TEXT);
""",
    12: """
CREATE TABLE handoffs (id INTEGER PRIMARY KEY,request TEXT REFERENCES external_work,owner TEXT,actor TEXT,evidence TEXT,at TEXT);
CREATE TABLE wait_owners (wait_id INTEGER REFERENCES waits,resolver INTEGER REFERENCES jobs,attempt INTEGER,owner TEXT,PRIMARY KEY(wait_id,resolver));
CREATE TABLE managed_requests (request TEXT PRIMARY KEY,job INTEGER,attempt INTEGER,session INTEGER REFERENCES sessions,operation TEXT,digest TEXT,outcome TEXT,at TEXT,FOREIGN KEY(job,attempt) REFERENCES attempts);
ALTER TABLE directives ADD COLUMN identity TEXT;
ALTER TABLE directives ADD COLUMN expires TEXT;
UPDATE directives SET identity=source;
CREATE TABLE instruction_events (id INTEGER PRIMARY KEY,project TEXT,scope TEXT,identity TEXT,source TEXT,action TEXT,state TEXT,actor TEXT,at TEXT,expires TEXT);
INSERT INTO instruction_events(project,scope,identity,source,action,state,actor,at)
 SELECT d.project,d.scope,d.identity,d.source,'migration',d.state,m.sender,m.sent FROM directives d JOIN messages m ON m.id=d.source;
""",
    11: """
CREATE TABLE organization_designs (name TEXT,revision TEXT,analysis TEXT,version TEXT,body TEXT NOT NULL,PRIMARY KEY(name,revision));
CREATE TABLE adoptions (id INTEGER PRIMARY KEY,project TEXT REFERENCES projects,name TEXT,revision TEXT,actor TEXT,reason TEXT,at TEXT,FOREIGN KEY(name,revision) REFERENCES organization_designs);
CREATE TABLE observations (id INTEGER PRIMARY KEY,goal INTEGER REFERENCES goals,actor TEXT,options TEXT,conditions TEXT,output TEXT,at TEXT);
ALTER TABLE goal_results ADD COLUMN observation INTEGER REFERENCES observations;
CREATE TABLE requirements (scope TEXT,subject TEXT,revision TEXT,body TEXT,exceptions TEXT,PRIMARY KEY(scope,subject,revision));
CREATE TABLE requirement_changes (id INTEGER PRIMARY KEY,scope TEXT,subject TEXT,previous TEXT,revision TEXT,action TEXT,affected TEXT,effective TEXT,actor TEXT,reason TEXT,FOREIGN KEY(scope,subject,revision) REFERENCES requirements);
CREATE TABLE exceptions (id INTEGER PRIMARY KEY,scope TEXT,subject TEXT,revision TEXT,rule TEXT,project TEXT,task TEXT,purpose TEXT,actor TEXT,reason TEXT,expires TEXT,FOREIGN KEY(scope,subject,revision) REFERENCES requirements);
""",
    10: """
ALTER TABLE operation_calls ADD COLUMN digest TEXT;
CREATE UNIQUE INDEX operation_request ON operation_calls(digest) WHERE state IN ('reserved','sending','unknown');
ALTER TABLE setup_tests ADD COLUMN owner TEXT;
ALTER TABLE setup_tests ADD COLUMN lock_id TEXT;
CREATE TABLE recoveries (id TEXT PRIMARY KEY,kind TEXT,actor TEXT,outcome TEXT,evidence TEXT,at TEXT);
""",
    9: """
CREATE TABLE managed_targets (name TEXT PRIMARY KEY,config TEXT,revision TEXT,test_id TEXT);
CREATE TABLE setup_plans (id TEXT PRIMARY KEY,config TEXT NOT NULL,base_revision INTEGER NOT NULL,report TEXT NOT NULL,created TEXT NOT NULL,approved TEXT,actor TEXT);
CREATE TABLE setup_tests (id TEXT PRIMARY KEY,plan TEXT REFERENCES setup_plans,deployment TEXT,mode TEXT,revision TEXT,binary TEXT,state TEXT,actor TEXT,at TEXT,detail TEXT);
CREATE INDEX setup_evidence ON setup_tests(plan,deployment,at);
CREATE UNIQUE INDEX one_probe ON setup_tests(plan,deployment) WHERE state IN ('reserved','sending','unknown');
""",
    8: """
CREATE TABLE operation_state (id INTEGER PRIMARY KEY CHECK(id=1),organization TEXT NOT NULL,generation INTEGER NOT NULL,revision INTEGER NOT NULL,state TEXT NOT NULL CHECK(state IN ('closed','open','closing')),config TEXT NOT NULL,actor TEXT NOT NULL,at TEXT NOT NULL);
CREATE TABLE operation_commands (id TEXT PRIMARY KEY,request TEXT NOT NULL,result TEXT NOT NULL,at TEXT NOT NULL);
CREATE TABLE operation_calls (id TEXT PRIMARY KEY,generation INTEGER,kind TEXT,state TEXT,owner TEXT,pid INTEGER,started TEXT,job INTEGER REFERENCES jobs,attempt INTEGER,evidence TEXT,updated TEXT);
CREATE INDEX outstanding_calls ON operation_calls(state,generation);
""",
    7: """
CREATE TABLE review_schedule (id INTEGER PRIMARY KEY,project TEXT NOT NULL REFERENCES projects,scope TEXT NOT NULL,subjects TEXT NOT NULL,owner TEXT NOT NULL,trigger TEXT NOT NULL,start TEXT NOT NULL,end TEXT NOT NULL,due TEXT NOT NULL,UNIQUE(project,scope,subjects,trigger,start,end));
CREATE TABLE findings (id INTEGER PRIMARY KEY,schedule INTEGER REFERENCES review_schedule,kind TEXT,actor TEXT,content TEXT,request TEXT REFERENCES messages,refs TEXT,evidence TEXT,at TEXT);
CREATE TABLE knowledge (id INTEGER PRIMARY KEY,finding INTEGER REFERENCES findings,author TEXT,content TEXT,conditions TEXT,at TEXT);
CREATE TABLE improvements (id INTEGER PRIMARY KEY,hypothesis INTEGER REFERENCES findings,candidate INTEGER REFERENCES candidate_reviews(candidate),previous INTEGER REFERENCES improvements,proposer TEXT,owner TEXT,rule TEXT,metric TEXT,baseline TEXT,due TEXT,state TEXT,created TEXT);
CREATE TABLE change_events (id INTEGER PRIMARY KEY,change_id INTEGER REFERENCES improvements,action TEXT,actor TEXT,rule TEXT,evidence TEXT,at TEXT);
CREATE TABLE skill_releases (name TEXT PRIMARY KEY,change_id INTEGER UNIQUE REFERENCES improvements);
CREATE TABLE effects (change_id INTEGER PRIMARY KEY REFERENCES improvements,actor TEXT,after TEXT,factors TEXT,at TEXT);
""",
    6: """
ALTER TABLE acp_runs ADD COLUMN generation INTEGER NOT NULL DEFAULT 0;
CREATE TABLE deployment_history (name TEXT,generation INTEGER,revision TEXT,actor TEXT,evidence TEXT,at TEXT,PRIMARY KEY(name,generation));
CREATE TABLE capability_tests (id INTEGER PRIMARY KEY,name TEXT,generation INTEGER,feature TEXT,model TEXT,series TEXT,passed INTEGER,evidence TEXT,at TEXT,FOREIGN KEY(name,generation) REFERENCES deployment_history);
CREATE TABLE external_work (request TEXT PRIMARY KEY,job INTEGER,attempt INTEGER,deployment TEXT,generation INTEGER,reservation INTEGER UNIQUE REFERENCES reservations,features TEXT,recovery TEXT,state TEXT,transfer TEXT,manifest TEXT,FOREIGN KEY(job,attempt) REFERENCES attempts,FOREIGN KEY(deployment,generation) REFERENCES deployment_history);
CREATE TABLE external_observations (id INTEGER PRIMARY KEY,request TEXT REFERENCES external_work,actor TEXT,state TEXT,evidence TEXT,at TEXT);
""",
    5: """
CREATE TABLE task_analysis (analysis TEXT,version TEXT,task TEXT,body TEXT,basis TEXT,digest TEXT,inherits TEXT,PRIMARY KEY(analysis,version,task));
CREATE TABLE task_reviews (id INTEGER PRIMARY KEY,analysis TEXT,version TEXT,task TEXT,reviewer TEXT,evidence TEXT,confirmed INTEGER,at TEXT,FOREIGN KEY(analysis,version,task) REFERENCES task_analysis);
CREATE TABLE task_links (analysis TEXT,version TEXT,task TEXT,relation TEXT,kind TEXT,object_id TEXT,revision TEXT,PRIMARY KEY(analysis,version,task,relation,kind,object_id,revision),FOREIGN KEY(analysis,version,task) REFERENCES task_analysis);
CREATE INDEX dependencies ON task_links(kind,object_id,revision);
CREATE TABLE departments (name TEXT PRIMARY KEY,parent TEXT REFERENCES departments);
CREATE TABLE reporting (agent TEXT,supervisor TEXT,PRIMARY KEY(agent,supervisor));
CREATE TABLE assignments (project TEXT REFERENCES projects,analysis TEXT,version TEXT,task TEXT,role TEXT,agent TEXT,start TEXT,end TEXT,PRIMARY KEY(project,analysis,version,task,role,start),FOREIGN KEY(analysis,version,task) REFERENCES task_analysis);
CREATE TABLE candidates (id INTEGER PRIMARY KEY,kind TEXT,name TEXT,revision TEXT,content TEXT,tests TEXT,UNIQUE(kind,name,revision));
CREATE TABLE candidate_reviews (candidate INTEGER REFERENCES candidates,actor TEXT,evidence TEXT,at TEXT,PRIMARY KEY(candidate));
CREATE TABLE goals (id INTEGER PRIMARY KEY,project TEXT REFERENCES projects,parent INTEGER REFERENCES goals,owner TEXT,evaluator TEXT,period TEXT,criteria TEXT);
CREATE TABLE goal_results (id INTEGER PRIMARY KEY,goal INTEGER REFERENCES goals,stage TEXT,actor TEXT,options TEXT,evidence TEXT,ranking TEXT,at TEXT);
""",
    4: """
CREATE TABLE task_edges (project TEXT REFERENCES projects,parent TEXT,child TEXT,PRIMARY KEY(project,child));
CREATE TABLE workflow_scopes (job INTEGER PRIMARY KEY REFERENCES jobs,scope TEXT,agent TEXT,name TEXT);
CREATE TABLE completed_steps (job INTEGER, attempt INTEGER, step TEXT, result TEXT, PRIMARY KEY(job,attempt,step), FOREIGN KEY(job,attempt) REFERENCES attempts);
CREATE TABLE messages (id TEXT PRIMARY KEY,job INTEGER,attempt INTEGER,sender TEXT,recipient TEXT,purpose TEXT,refs TEXT,sent TEXT,received TEXT,opened TEXT,answer TEXT,answered TEXT,FOREIGN KEY(job,attempt) REFERENCES attempts);
CREATE TABLE session_sources (root INTEGER REFERENCES sessions,ref TEXT,PRIMARY KEY(root,ref));
CREATE TABLE directives (project TEXT REFERENCES projects,scope TEXT,source TEXT REFERENCES messages, state TEXT,judge TEXT,PRIMARY KEY(project,scope,source));
CREATE UNIQUE INDEX active_directive ON directives(project,scope) WHERE state='active';
""",
    3: """
CREATE TABLE invocations (
    token TEXT PRIMARY KEY, job INTEGER, attempt INTEGER, operation TEXT, digest TEXT,
    state TEXT, at TEXT, evidence TEXT, FOREIGN KEY(job,attempt) REFERENCES attempts
);
CREATE UNIQUE INDEX unresolved_call ON invocations(job,attempt,operation) WHERE state='unknown';
""",
    2: """
CREATE TABLE capacities (name TEXT PRIMARY KEY, capacity INTEGER NOT NULL);
CREATE TABLE reservations (
    id INTEGER PRIMARY KEY, job INTEGER, attempt INTEGER, token TEXT, needs TEXT,
    priority INTEGER, requested_at TEXT, state TEXT, review_at TEXT, evidence TEXT,
    UNIQUE(job,attempt,token), FOREIGN KEY(job,attempt) REFERENCES attempts
);
CREATE UNIQUE INDEX one_request ON reservations(job,attempt) WHERE state IN ('waiting','held');
CREATE TABLE artifacts (
    id INTEGER PRIMARY KEY, name TEXT, version TEXT, project TEXT,
    job INTEGER, attempt INTEGER, author TEXT, manifest TEXT, created_at TEXT,
    UNIQUE(project,name,version), FOREIGN KEY(job,attempt) REFERENCES attempts
);
CREATE TABLE evaluations (
    id INTEGER PRIMARY KEY, artifact INTEGER REFERENCES artifacts, project TEXT, purpose TEXT,
    criteria TEXT, reviewer TEXT, verdict TEXT, conditions TEXT, evidence TEXT, at TEXT
);
CREATE TABLE acceptances (
    id INTEGER PRIMARY KEY, artifact INTEGER REFERENCES artifacts, evaluation INTEGER REFERENCES evaluations,
    project TEXT, purpose TEXT, name TEXT, actor TEXT, previous INTEGER REFERENCES acceptances, at TEXT
);
CREATE INDEX accepted_scope ON acceptances(project,purpose,name,id);
""",
}


def initialize(db, base):
    version = db.execute("PRAGMA user_version").fetchone()[0]
    if version == VERSION:
        return
    if version > VERSION:
        raise ValueError("管理台帳の版がこの agokit と一致しません。")
    # executescript would implicitly commit BEGIN IMMEDIATE before upgrading.
    statement = ""
    script = base + UPGRADE if version == 0 else ""
    script += "".join(STEPS[i] for i in range(max(version, 1) + 1, VERSION + 1))
    for line in script.splitlines(keepends=True):
        statement += line
        if sqlite3.complete_statement(statement):
            db.execute(statement)
            statement = ""
    if statement.strip() or db.execute("PRAGMA foreign_key_check").fetchone():
        raise ValueError("管理台帳の移行を完了できません。")
    db.execute(f"PRAGMA user_version={VERSION}")
