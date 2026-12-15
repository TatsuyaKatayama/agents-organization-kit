import sys
from pathlib import Path

import yaml
from test_cli import OrganizationCase

from examples.add_echo import add_echo

AGENT = """
import json,sys
value='auto'
for line in sys.stdin:
 r=json.loads(line)
 m=r['method']
 if 'id' not in r: continue
 if m=='initialize':
    data={'protocolVersion':1,'agentCapabilities':{'loadSession':True}}
 elif m=='session/prompt':
    if value=='switch':
        print(json.dumps({'jsonrpc':'2.0','method':'session/update','params':{'sessionId':'s','update':{'sessionUpdate':'config_option_update','configOptions':[]}}}),flush=True)
    data={'stopReason':'end_turn'}
 else:
    if m=='session/set_config_option' and r['params']['value']!='reject':
        value=r['params']['value']
    data={'configOptions':[{'category':'model','id':'engine','type':'select','name':'Model','currentValue':value,'options':[{'value':v,'name':v} for v in ['auto','fixed','switch','reject']]}]}
    if m=='session/new':data['sessionId']='s'
 print(json.dumps({'jsonrpc':'2.0','id':r['id'],'result':data}),flush=True)
"""


class ModelsTest(OrganizationCase):
    def setUp(self):
        super().setUp()
        add_echo(self.root)
        script = self.root / "agent.py"
        script.write_text(AGENT)
        Path("runtimes/echo.yaml").write_text(
            yaml.safe_dump(
                {"command": [sys.executable, str(script)], "transport": "stdio", "protocol": "acp"}
            )
        )

    def test_listing_and_failure(self):
        args = ("deployment", "models", "checker-local")
        self.assertEqual(self.run_cli(*args)["models"], ["auto", "fixed", "switch", "reject"])
        key = self.run_cli("setup")["candidate"]
        self.assertEqual(
            self.run_cli(*args, "--candidate", key, "--model", "fixed")["configured"], "fixed"
        )
        for value in ("absent", "reject"):
            self.assertIn("モデル", self.run_cli(*args, "--model", value, error=True))

    def test_turn(self):
        rev = self.run_cli("deployment", "show", "checker-local")["revision"]
        path = Path("deployments/checker-local.yaml")
        path.write_text(path.read_text() + "model: fixed\n")
        self.assertNotEqual(rev, self.run_cli("deployment", "show", "checker-local")["revision"])
        _, parent = self.start()
        args = ("ask", "checker-local", "test", "--project", "test", "--parent", parent)
        result = self.run_cli(*args)
        self.assertEqual(result["usage"]["model"]["configured"], "fixed")
        self.assertIsNone(result["usage"]["model"]["executed"])
        restored = self.run_cli("session", "resume", str(result["session"]), "continue")
        self.assertEqual(restored["usage"]["model"]["configured"], "fixed")
        path.write_text(path.read_text().replace("fixed", "switch"))
        self.run_cli(*args, exit_code=1)
        self.assertTrue(self.run_cli("usage")["turns"][-1]["model"]["mismatch"])
