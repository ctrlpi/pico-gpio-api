#!/usr/bin/env python3
import sys
import os
import time
import unittest
import json
import tempfile
import socket
import shutil
import subprocess
import http.client
import urllib.request
import urllib.error

def find_free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]

class HttpResponse:
    def __init__(self, status_code, body_bytes):
        self.status_code = status_code
        self._body = body_bytes

    def json(self):
        return json.loads(self._body.decode("utf-8"))

    @property
    def text(self):
        return self._body.decode("utf-8")

class TestPicoGpioApi(unittest.TestCase):
    def __str__(self):
        return self._testMethodName

    @classmethod
    def setUpClass(cls):
        cls.repo_dir = os.path.dirname(os.path.abspath(__file__))
        cls.app_py = os.path.join(cls.repo_dir, "app.py")
        cls.mocks_dir = os.path.join(cls.repo_dir, "test_mocks")

        cls.port = find_free_port()
        cls.base_url = f"http://127.0.0.1:{cls.port}"
        cls.api_key = "test-secret-key"
        cls.headers = {"Api-Key": cls.api_key}

        # Isolated temporary working directory so state files (config.json,
        # status.json, agent.log) never touch the repository.
        cls.temp_dir = tempfile.mkdtemp(prefix="pico_gpio_api_test_")

        # Initial config.json with our test API key
        with open(os.path.join(cls.temp_dir, "config.json"), "w") as f:
            json.dump({"api_key": cls.api_key, "name": "test-pico"}, f)

        # Set up a test sensor script in scripts/ inside the temp directory
        scripts_dir = cls.scripts_dir = os.path.join(cls.temp_dir, "scripts")
        os.makedirs(scripts_dir, exist_ok=True)
        cls.test_script_name = "test_ci_sensor.py"
        cls.test_script_path = os.path.join(scripts_dir, cls.test_script_name)
        with open(cls.test_script_path, "w") as f:
            f.write("def read(*args):\n    return {'value': 42}\n")

        # Environment with test_mocks on PYTHONPATH and PICO_PORT override
        env = dict(os.environ)
        existing_pythonpath = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = (cls.mocks_dir + os.pathsep + existing_pythonpath) if existing_pythonpath else cls.mocks_dir
        env["PICO_PORT"] = str(cls.port)

        cmd = [sys.executable, cls.app_py]
        cls.server_proc = subprocess.Popen(
            cmd,
            cwd=cls.temp_dir,
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL
        )

        # Wait for the HTTP server to respond
        deadline = time.time() + 10.0
        started = False
        while time.time() < deadline:
            if cls.server_proc.poll() is not None:
                raise RuntimeError(f"Pico server process exited prematurely with code {cls.server_proc.returncode}")
            try:
                res = cls.request("GET", "/hello", timeout=0.5)
                if res.status_code == 200:
                    started = True
                    break
            except Exception:
                pass
            time.sleep(0.1)

        if not started:
            cls.server_proc.terminate()
            raise RuntimeError("Timed out waiting for pico-gpio-api server to start")

    @classmethod
    def tearDownClass(cls):
        if hasattr(cls, "server_proc") and cls.server_proc:
            cls.server_proc.terminate()
            try:
                cls.server_proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                cls.server_proc.kill()
                cls.server_proc.wait()

        if hasattr(cls, "temp_dir") and os.path.exists(cls.temp_dir):
            shutil.rmtree(cls.temp_dir, ignore_errors=True)

    @classmethod
    def request(cls, method, path, headers=None, json_data=None, data_bytes=None, timeout=3):
        url = f"{cls.base_url}{path}"
        hdrs = dict(headers or {})
        body = None
        if json_data is not None:
            body = json.dumps(json_data).encode("utf-8")
            hdrs["Content-Type"] = "application/json"
        elif data_bytes is not None:
            body = data_bytes

        req = urllib.request.Request(url, data=body, headers=hdrs, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return HttpResponse(resp.status, resp.read())
        except urllib.error.HTTPError as e:
            return HttpResponse(e.code, e.read())

    def get(self, path, headers=None, timeout=3):
        return self.request("GET", path, headers=headers, timeout=timeout)

    def post(self, path, headers=None, json=None, data=None, timeout=3):
        return self.request("POST", path, headers=headers, json_data=json, data_bytes=data, timeout=timeout)

    def test_hello(self):
        """GET /hello succeeds without auth and returns device name"""
        res = self.get("/hello")
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertIn("name", data)

    def test_auth_enforced(self):
        """Protected endpoints reject requests with missing or invalid Api-Key with 403"""
        res_no_auth = self.get("/config/read")
        self.assertEqual(res_no_auth.status_code, 403)

        res_bad_auth = self.get("/config/read", headers={"Api-Key": "invalid-key"})
        self.assertEqual(res_bad_auth.status_code, 403)

        res_ok = self.get("/config/read", headers=self.headers)
        self.assertEqual(res_ok.status_code, 200)

    def test_config_read(self):
        """GET /config/read returns complete agent configuration"""
        res = self.get("/config/read", headers=self.headers)
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertIn("agent", data)
        self.assertIn("settings", data)
        self.assertIn("gpios", data)
        self.assertIn("sensors", data)
        self.assertIn("platform", data["agent"])
        self.assertIn("version", data["agent"])

    def test_config_update(self):
        """POST /config/update applies runtime configuration changes"""
        res = self.post("/config/update", headers=self.headers, json={"log_days": 14})
        self.assertEqual(res.status_code, 200)

        read_res = self.get("/config/read", headers=self.headers)
        self.assertEqual(read_res.json().get("settings", {}).get("log_days"), 14)

        # Restore
        self.post("/config/update", headers=self.headers, json={"log_days": 7})

    def _key_status(self, port, headers):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
        conn.request("GET", "/config/read", headers=headers)
        return conn.getresponse().status

    def test_bad_api_key_is_ignored(self):
        """An empty, null or non-text api_key on /config/load or /config/update counts as no key:
        the current key keeps working, and no empty, missing or default key gets in"""
        try:
            for bad in ("", None, [], {}, True):
                self.post("/config/load", headers=self.headers, json={"api_key": bad})
                self.post("/config/update", headers=self.headers, json={"api_key": bad})
                self.assertEqual(self._key_status(self.port, self.headers), 200, repr(bad))
                for other in ({"Api-Key": ""}, {}, {"Api-Key": "your-secret-key"}):
                    self.assertEqual(self._key_status(self.port, other), 403, f"{bad!r} {other}")
        finally:
            self.post("/config/update", headers=self.headers, json={"api_key": self.api_key})

    def test_bad_api_key_in_config_file_means_default(self):
        """A config.json whose api_key is missing, empty, null or not text starts on the
        default key, never with an open or locked agent"""
        for stored in (None, "", "missing", ["x"]):
            temp = tempfile.mkdtemp(prefix="board_key_test_")
            port = find_free_port()
            config = {"name": "key-test"} if stored == "missing" else {"name": "key-test", "api_key": stored}
            with open(os.path.join(temp, "config.json"), "w") as f:
                json.dump(config, f)
            env = dict(os.environ)
            env["PYTHONPATH"] = os.pathsep.join([self.mocks_dir, self.repo_dir])
            env["PICO_PORT"] = env["ESP32_PORT"] = str(port)
            proc = subprocess.Popen([sys.executable, self.app_py], cwd=temp, env=env,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:
                deadline = time.time() + 10
                while time.time() < deadline:
                    try:
                        if self._key_status(port, {"Api-Key": "your-secret-key"}) == 200:
                            break
                    except OSError:
                        time.sleep(0.1)
                self.assertEqual(self._key_status(port, {"Api-Key": "your-secret-key"}), 200, repr(stored))
                for other in ({"Api-Key": ""}, {}):
                    self.assertEqual(self._key_status(port, other), 403, f"{stored!r} {other}")
            finally:
                proc.terminate()
                proc.wait(timeout=5)
                shutil.rmtree(temp, ignore_errors=True)

    def test_numbers_stored_as_text(self):
        """A number sent for a key, name, URL or script is stored as text"""
        name = self.get("/config/read", headers=self.headers).json().get("name")
        res = self.post("/config/update", headers=self.headers, json={"name": 77, "webhook_key": 7, "matter_key": 8})
        self.assertEqual(res.status_code, 200)
        cfg = self.get("/config/read", headers=self.headers).json()
        self.assertEqual(cfg["name"], "77")
        self.assertEqual(cfg["notifications"]["webhook_key"], "7")
        self.assertEqual(cfg["bridges"]["matter_key"], "8")
        # A numeric api_key becomes "4242", which then authenticates.
        self.assertEqual(self.post("/config/update", headers=self.headers, json={"api_key": 4242}).status_code, 200)
        try:
            self.assertEqual(self.get("/config/read", headers={"Api-Key": "4242"}).status_code, 200)
        finally:
            self.post("/config/update", headers={"Api-Key": "4242"}, json={"api_key": self.api_key})
        self.post("/config/update", headers=self.headers, json={"name": name, "webhook_key": "", "matter_key": ""})
        # The same on /config/load, and for a pin name and a sensor script.
        res = self.post("/config/load", headers=self.headers, json={"name": 9, "gpios": {"26": {"type": "output", "name": 777}}})
        self.assertEqual(res.status_code, 200)
        cfg = self.get("/config/read", headers=self.headers).json()
        self.assertEqual(cfg["name"], "9")
        self.assertEqual(cfg["gpios"]["26"]["name"], "777")
        self.post("/config/load", headers=self.headers, json={"name": name})
        self.assertEqual(self.post("/gpio/config/26", headers=self.headers, json={"type": "output", "name": 778}).status_code, 200)
        self.assertEqual(self.get("/gpio/read/26", headers=self.headers).json().get("name"), "778")
        res = self.post("/sensor/config/numeric", headers=self.headers, json={"script": 123})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json().get("script"), "123")
        self.post("/sensor/config/numeric", headers=self.headers, json={"remove": True})
        self.post("/gpio/config/26", headers=self.headers, json={"type": "remove"})

    def test_config_load(self):
        """POST /config/load loads bulk JSON configuration"""
        payload = {
            "gpios": {
                "26": {"name": "loaded_pin", "type": "output", "init": 0}
            }
        }
        res = self.post("/config/load", headers=self.headers, json=payload)
        self.assertEqual(res.status_code, 200)
        read_res = self.get("/config/read", headers=self.headers)
        self.assertIn("26", read_res.json().get("gpios", {}))

    def test_gpio_config_and_read(self):
        """POST /gpio/config configures a pin; GET /gpio/read reads by pin and alias"""
        res = self.post(
            "/gpio/config/26",
            headers=self.headers,
            json={"name": "relay", "type": "output", "init": 0, "reversed": True}
        )
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data.get("name"), "relay")
        self.assertEqual(data.get("reversed"), True)
        self.assertEqual(data.get("gpio"), 26)

        # Read by pin number
        read_pin = self.get("/gpio/read/26", headers=self.headers)
        self.assertEqual(read_pin.status_code, 200)
        pin_data = read_pin.json()
        self.assertEqual(pin_data.get("value"), 0)
        self.assertEqual(pin_data.get("name"), "relay")

        # Read by alias name
        read_alias = self.get("/gpio/read/relay", headers=self.headers)
        self.assertEqual(read_alias.status_code, 200)
        self.assertEqual(read_alias.json().get("gpio"), 26)

    def test_gpio_write_and_toggle(self):
        """POST /gpio/write supports setting 1, 0, and 'toggle'"""
        self.post("/gpio/config/26", headers=self.headers, json={"type": "output", "init": 0})

        # Write 1
        w1 = self.post("/gpio/write/26", headers=self.headers, json={"value": 1})
        self.assertEqual(w1.status_code, 200)
        self.assertEqual(w1.json().get("value"), 1)

        r1 = self.get("/gpio/read/26", headers=self.headers)
        self.assertEqual(r1.json().get("value"), 1)

        # Toggle to 0
        wt = self.post("/gpio/write/26", headers=self.headers, json={"value": "toggle"})
        self.assertEqual(wt.status_code, 200)
        self.assertEqual(wt.json().get("value"), 0)

        # Write 0
        w0 = self.post("/gpio/write/26", headers=self.headers, json={"value": 0})
        self.assertEqual(w0.status_code, 200)
        self.assertEqual(w0.json().get("value"), 0)

    def test_gpio_pulse_duration(self):
        """POST /gpio/write with duration pulses the output and reverts"""
        self.post("/gpio/config/26", headers=self.headers, json={"type": "output", "init": 0})
        pulse = self.post("/gpio/write/26", headers=self.headers, json={"value": 1, "duration": 0.2})
        self.assertEqual(pulse.status_code, 200)
        self.assertEqual(pulse.json().get("value"), 1)

        # Wait for duration pulse to revert
        time.sleep(0.35)
        r = self.get("/gpio/read/26", headers=self.headers)
        self.assertEqual(r.json().get("value"), 0)

    def test_gpio_read_all(self):
        """GET /gpio/read returns all configured pins"""
        self.post("/gpio/config/26", headers=self.headers, json={"type": "output", "init": 0})
        r = self.get("/gpio/read", headers=self.headers)
        self.assertEqual(r.status_code, 200)
        data = r.json()
        self.assertIsInstance(data, dict)
        self.assertIn("26", data)

    def test_gpio_watched(self):
        """GET /gpio/watched returns the map/list of watched pins"""
        r = self.get("/gpio/watched", headers=self.headers)
        self.assertEqual(r.status_code, 200)
        data = r.json()
        self.assertIn("watched", data)
        self.assertIsInstance(data["watched"], (dict, list))

    def test_gpio_remove(self):
        """POST /gpio/config with type='remove' deletes pin configuration"""
        self.post("/gpio/config/19", headers=self.headers, json={"type": "output"})
        r_rem = self.post("/gpio/config/19", headers=self.headers, json={"type": "remove"})
        self.assertEqual(r_rem.status_code, 200)
        self.assertEqual(r_rem.json().get("status"), "removed")

        r_read = self.get("/gpio/read", headers=self.headers)
        self.assertNotIn("19", r_read.json())

    def test_gpio_scan(self):
        """GET /gpio/scan reports scanned Pico GPIO pins"""
        r = self.get("/gpio/scan", headers=self.headers)
        self.assertEqual(r.status_code, 200)
        data = r.json()
        self.assertIn("gpios", data)
        self.assertIsInstance(data["gpios"], list)

    def test_gpio_scan_value_only_when_reversed(self):
        """A scan entry carries `value` and `reversed` only for a reversed pin, where value = 1 - level"""
        self.post("/gpio/config/26", headers=self.headers, json={"type": "output", "reversed": True})
        self.post("/gpio/config/5", headers=self.headers, json={"type": "output", "reversed": False})
        try:
            pins = {p["gpio"]: p for p in self.get("/gpio/scan", headers=self.headers).json()["gpios"]}
            self.assertEqual(pins[26]["reversed"], True)
            self.assertEqual(pins[26]["value"], 1 - pins[26]["level"])
            for gpio, p in pins.items():
                if gpio != 26:
                    self.assertNotIn("value", p, p)
                    self.assertNotIn("reversed", p, p)
        finally:
            self.post("/gpio/config/26", headers=self.headers, json={"type": "remove"})
            self.post("/gpio/config/5", headers=self.headers, json={"type": "remove"})

    def test_sensor_config_and_read(self):
        """POST /sensor/config and GET /sensor/read correctly execute and manage scripts"""
        r_cfg = self.post(
            "/sensor/config/test_sens",
            headers=self.headers,
            json={"script": self.test_script_name}
        )
        self.assertEqual(r_cfg.status_code, 200)
        self.assertEqual(r_cfg.json().get("name"), "test_sens")

        # Single-field unwraps value
        r_read = self.get("/sensor/read/test_sens", headers=self.headers)
        self.assertEqual(r_read.status_code, 200)
        self.assertEqual(r_read.json().get("test_sens"), 42)

        # Merged read
        r_all = self.get("/sensor/read", headers=self.headers)
        self.assertEqual(r_all.status_code, 200)
        self.assertIn("test_sens", r_all.json())

        # Remove sensor
        r_del = self.post("/sensor/config/test_sens", headers=self.headers, json={"remove": True})
        self.assertEqual(r_del.status_code, 200)
        self.assertEqual(r_del.json().get("status"), "removed")

        # 404 after removal
        r_gone = self.get("/sensor/read/test_sens", headers=self.headers)
        self.assertEqual(r_gone.status_code, 404)

    def test_sensor_security_path_traversal(self):
        """Sensor configuration rejects path traversal attempts with 400"""
        for bad in ["../main.py", "/bin/sh", "/etc/passwd", "scripts/test.py", ".hidden"]:
            r = self.post("/sensor/config/pwn", headers=self.headers, json={"script": bad})
            self.assertEqual(r.status_code, 400, f"Expected 400 for bad path: {bad}")

    def test_sensor_security_arg_injection(self):
        """Sensor configuration rejects shell injection characters in arguments with 400"""
        for bad in [
            f"{self.test_script_name} ; rm -rf /",
            f"{self.test_script_name} && echo hi",
            f"{self.test_script_name} $(whoami)"
        ]:
            r = self.post("/sensor/config/pwn", headers=self.headers, json={"script": bad})
            self.assertEqual(r.status_code, 400, f"Expected 400 for injection: {bad}")

    def _script(self, action, name, body=None, headers=None):
        if action == "read":
            return self.get(f"/script/read/{name}", headers=headers or self.headers)
        return self.post(f"/script/{action}/{name}", headers=headers or self.headers, json=body)

    def test_script_write_list_read_run_remove(self):
        """/script/* writes, lists, reads, runs (in-process: read(*args) or result) and removes a script"""
        name, err_name = "test_ci_script.py", "test_ci_script_err.py"
        src = "def read(*args):\n    return 'hi ' + ' '.join(args)\n"
        try:
            r = self._script("write", name, {"content": src})
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.json(), {"name": name, "size": len(src)})

            r = self.get("/script/list", headers=self.headers)
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.json()["write"], "enabled")
            entry = next(e for e in r.json()["scripts"] if e["name"] == name)
            self.assertEqual(entry["size"], len(src))
            self.assertRegex(entry["modified"], r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")

            r = self._script("read", name)
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.json(), {"name": name, "content": src})

            r = self._script("run", name, {"args": ["a1", 22]})
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.json(), {"name": name, "exit_code": 0, "output": "hi a1 22"})

            # Overwrite with a `result` script, a dict reply comes back as JSON text, and a
            # script that raises exits 1. No body at all is fine.
            self.assertEqual(self._script("write", name, {"content": "result = 'v2'\n"}).status_code, 200)
            self.assertEqual(self._script("run", name).json()["output"], "v2")
            self.assertEqual(self._script("write", name, {"content": "result = {'a': 1}\n"}).status_code, 200)
            self.assertEqual(json.loads(self._script("run", name).json()["output"]), {"a": 1})
            self.assertEqual(self._script("write", err_name, {"content": "def read():\n    return 1 / 0\n"}).status_code, 200)
            r = self.post(f"/script/run/{err_name}", headers=self.headers)
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.json()["exit_code"], 1)

            r = self._script("write", name, {"remove": True})
            self.assertEqual(r.json(), {"name": name, "status": "removed"})
            self.assertEqual(self._script("read", name).status_code, 404)
            self.assertEqual(self._script("run", name).status_code, 404)
            self.assertEqual(self._script("write", name, {"remove": True}).json()["status"], "not found")
        finally:
            for n in (name, err_name):
                p = os.path.join(self.scripts_dir, n)
                if os.path.exists(p):
                    os.remove(p)

    def test_script_write_refused_with_default_key(self):
        """/script/write answers 403 while api_key is the shipped default"""
        default = {"Api-Key": "your-secret-key"}
        self.assertEqual(self.post("/config/update", headers=self.headers, json={"api_key": "your-secret-key"}).status_code, 200)
        try:
            self.assertEqual(self._script("write", "test_ci_default.py", {"content": "result = 1"}, default).status_code, 403)
            self.assertEqual(self.get("/script/list", headers=default).json()["write"], "default_key")
            self.assertFalse(os.path.exists(os.path.join(self.scripts_dir, "test_ci_default.py")))
        finally:
            self.post("/config/update", headers=default, json={"api_key": self.api_key})

    def test_script_write_lock(self):
        """/script/write can create write.lock, which then blocks every write and can't be changed or removed"""
        lock = os.path.join(self.scripts_dir, "write.lock")
        for name in ("write.lock", "WRITE.LOCK", "Write.Lock"):
            self.assertEqual(self._script("run", name).status_code, 400, name)
        self.assertFalse(os.path.exists(lock))
        try:
            r = self._script("write", "write.lock", {"content": "locked by the API"})
            self.assertEqual(r.status_code, 200)
            self.assertTrue(os.path.exists(lock))
            r = self.get("/script/list", headers=self.headers)
            self.assertEqual(r.json()["write"], "locked")
            self.assertIn("write.lock", [e["name"] for e in r.json()["scripts"]])
            self.assertEqual(self._script("write", "test_ci_locked.py", {"content": "result = 1"}).status_code, 403)
            self.assertEqual(self._script("write", self.test_script_name, {"remove": True}).status_code, 403)
            self.assertEqual(self._script("write", "write.lock", {"remove": True}).status_code, 403)
            self.assertEqual(self._script("write", "write.lock", {"content": ""}).status_code, 403)
            self.assertEqual(self._script("run", "write.lock").status_code, 400)
            self.assertTrue(os.path.exists(lock))
            self.assertTrue(os.path.exists(self.test_script_path))
            self.assertFalse(os.path.exists(os.path.join(self.scripts_dir, "test_ci_locked.py")))
            # Reads and runs still work while locked
            self.assertEqual(self._script("read", "write.lock").json()["content"], "locked by the API")
            self.assertEqual(self._script("read", self.test_script_name).status_code, 200)
            self.assertEqual(self._script("run", self.test_script_name).json()["exit_code"], 0)
        finally:
            if os.path.exists(lock):
                os.remove(lock)

    def test_script_bad_names_and_args(self):
        """/script/* rejects paths, hidden names, subfolders and non-alphanumeric args"""
        for action in ("read", "write", "run"):
            self.assertIn(self._script(action, "..%2Fmain.py", {"content": "x"}).status_code, (400, 404))
        for bad in [".hidden", "a%20b", "a..%5Cb"]:
            self.assertEqual(self._script("read", bad).status_code, 400, bad)
            self.assertEqual(self._script("write", bad, {"content": "x"}).status_code, 400, bad)
            self.assertEqual(self._script("run", bad).status_code, 400, bad)
        for bad in ["a%5Cb.py", "-rf", "x%00.py", "x" * 33]:
            self.assertEqual(self._script("write", bad, {"content": "x"}).status_code, 400, bad)
        # A subfolder is never listed, read, written or run
        sub = os.path.join(self.scripts_dir, "test_ci_dir")
        os.makedirs(sub, exist_ok=True)
        try:
            for action in ("read", "write", "run"):
                self.assertEqual(self._script(action, "test_ci_dir", {"content": "x"}).status_code, 400, action)
            r = self.get("/script/list", headers=self.headers)
            self.assertNotIn("test_ci_dir", [e["name"] for e in r.json()["scripts"]])
            self.assertEqual(os.listdir(sub), [])
        finally:
            os.rmdir(sub)
        self.assertEqual(self._script("run", self.test_script_name, {"args": ["a;b"]}).status_code, 400)
        self.assertEqual(self._script("run", self.test_script_name, {"args": "a"}).status_code, 422)
        self.assertEqual(self._script("write", "test_ci_x.py", {}).status_code, 400)
        self.assertEqual(self._script("read", "test_ci_missing.py").status_code, 404)
        # 32 characters is the longest name accepted
        long_name = "test_ci_" + "x" * 21 + "." + "py"
        self.assertEqual(len(long_name), 32)
        try:
            self.assertEqual(self._script("write", long_name, {"content": "result = 1"}).status_code, 200)
            self.assertEqual(self._script("read", long_name).status_code, 200)
        finally:
            p = os.path.join(self.scripts_dir, long_name)
            if os.path.exists(p):
                os.remove(p)
        self.assertEqual(self.get("/script/list").status_code, 403)

    def test_big_replies_exact_length(self):
        """Big replies carry an exact Content-Length and parse as JSON"""
        for path in ("/gpio/scan", "/config/read", "/logs", "/gpio/read"):
            with socket.create_connection(("127.0.0.1", self.port), timeout=5) as s:
                s.sendall(f"GET {path} HTTP/1.1\r\nHost: x\r\nApi-Key: {self.api_key}\r\n\r\n".encode())
                raw = b""
                while True:
                    chunk = s.recv(4096)
                    if not chunk:
                        break
                    raw += chunk
            head, _, body = raw.partition(b"\r\n\r\n")
            length = next(int(l.split(b":", 1)[1]) for l in head.split(b"\r\n")
                          if l.lower().startswith(b"content-length:"))
            self.assertEqual(length, len(body), path)
            json.loads(body)

    def test_logs(self):
        """GET /logs returns log tail list"""
        r = self.get("/logs", headers=self.headers)
        self.assertEqual(r.status_code, 200)
        self.assertIn("logs", r.json())
        self.assertIsInstance(r.json()["logs"], list)

    def test_body_size_limit(self):
        """Requests exceeding 8KB payload limit are refused cleanly with 400 or 413"""
        huge_data = {"dummy": "x" * 12000}
        r = self.post("/config/load", headers=self.headers, json=huge_data)
        self.assertIn(r.status_code, (400, 413))

    def test_body_near_cap_accepted(self):
        """A body just under the 8KB cap is read whole and accepted"""
        r = self.post("/config/update", headers=self.headers, json={"padding": "x" * 7500})
        self.assertEqual(r.status_code, 200)

    def test_reserved_pins_refused(self):
        """The Wi-Fi chip's pins (GP23, 24, 25, 29) can't be configured, read or written, and scan leaves them out"""
        for pin in (23, 24, 25, 29):
            self.assertEqual(self.post(f"/gpio/config/{pin}", headers=self.headers, json={"type": "output"}).status_code, 400, pin)
            self.assertEqual(self.get(f"/gpio/read/{pin}", headers=self.headers).status_code, 400, pin)
            self.assertEqual(self.post(f"/gpio/write/{pin}", headers=self.headers, json={"value": 1}).status_code, 400, pin)
        scanned = [p["gpio"] for p in self.get("/gpio/scan", headers=self.headers).json()["gpios"]]
        self.assertFalse({23, 24, 25, 29} & set(scanned), scanned)

    def test_https_webhook_refused_on_pico_w(self):
        """A Pico W (the mocked board) refuses an https webhook URL; plain http is accepted"""
        res = self.post("/config/update", headers=self.headers, json={"webhook_url": "https://example.com/hook"})
        self.assertEqual(res.status_code, 400)
        self.assertIn("Pico W", res.json().get("error", ""))
        cfg = self.get("/config/read", headers=self.headers).json()
        self.assertNotEqual(cfg["notifications"].get("webhook"), "https://example.com/hook")
        res = self.post("/config/update", headers=self.headers, json={"webhook_url": "http://example.com/hook"})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["notifications"]["webhook"], "http://example.com/hook")
        # /config/load drops an https URL instead of storing it.
        res = self.post("/config/load", headers=self.headers, json={"notifications": {"webhook": "https://example.com/hook"}})
        self.assertEqual(res.status_code, 200)
        self.assertFalse(res.json()["notifications"].get("webhook"))
        self.post("/config/update", headers=self.headers, json={"webhook_url": ""})

    def _cfg(self, pin, body):
        return self.post(f"/gpio/config/{pin}", headers=self.headers, json=body)

    def _wait_for_script_file(self, name, text, timeout=5):
        """Waits until scripts/<name> holds `text` (a pin script runs from the main loop)"""
        deadline = time.time() + timeout
        content = None
        while time.time() < deadline:
            r = self._script("read", name)
            if r.status_code == 200:
                content = r.json()["content"]
                if content == text:
                    return content
            time.sleep(0.1)
        return content

    def test_pin_script_config_and_validation(self):
        """A pin's script is set, stored canonical, read back, cleared, and refused when it is not a plain filename"""
        pin = lambda n: self.get(f"/gpio/read/{n}", headers=self.headers).json()
        try:
            r = self._cfg(17, {"type": "output", "script": "On:  relay.py   fast"})
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(r.json()["script"], "on:relay.py fast")
            self.assertEqual(pin(17)["script"], "on:relay.py fast")
            gpios = self.get("/config/read", headers=self.headers).json()["gpios"]
            self.assertEqual(gpios["17"]["script"], "on:relay.py fast")
            self.assertEqual(self._cfg(17, {"script": "OFF: relay.py"}).json()["script"], "off:relay.py")
            self.assertEqual(self._cfg(17, {"script": "relay.py"}).json()["script"], "relay.py")
            self.assertEqual(self._cfg(18, {"type": "input", "script": "on: relay.py"}).json()["script"], "on:relay.py")
            self.assertEqual(self._cfg(18, {"script": 5}).json()["script"], "5")
            for bad in ("../x.py", "sub/x.py", ".hidden", "relay.py a-b", "on:", "off: ", "a" * 33, "-x.py"):
                r = self._cfg(17, {"script": bad})
                self.assertEqual(r.status_code, 400, bad)
                self.assertEqual(pin(17)["script"], "relay.py", bad)
            for empty in ("", None):
                self._cfg(17, {"script": "relay.py"})
                self.assertNotIn("script", self._cfg(17, {"script": empty}).json())
                self.assertNotIn("script", pin(17))
            self._cfg(17, {"script": "relay.py"})
            self.assertNotIn("script", self._cfg(17, {"type": "vcc"}).json())
            body = {"gpios": {"19": {"type": "output", "script": "ON: relay.py"},
                              "20": {"type": "output", "script": "../bad.py"}}}
            self.assertEqual(self.post("/config/load", headers=self.headers, json=body).status_code, 200)
            gpios = self.get("/config/read", headers=self.headers).json()["gpios"]
            self.assertEqual(gpios["19"]["script"], "on:relay.py")
            self.assertNotIn("script", gpios["20"])
        finally:
            self.post("/config/load", headers=self.headers, json={})

    def test_pin_script_runs_on_output_changes(self):
        """An output's script runs when its value really changes: both ways with the value as the argument, or only on / off with none"""
        marker, script = "test_ci_pin.log", "test_ci_pin.py"
        src = ("def read(*args):\n"
               "    with open('" + marker + "', 'a') as f:\n"
               "        f.write(str(len(args)) + ' ' + ' '.join(args) + '\\n')\n")
        write = lambda v: self.assertEqual(self.post("/gpio/write/17", headers=self.headers, json={"value": v}).status_code, 200)
        reset = lambda: self.assertEqual(self._script("write", marker, {"content": ""}).status_code, 200)
        def arm(value):
            self._cfg(17, {"script": ""})
            reset()
            self.assertEqual(self._cfg(17, {"script": value}).status_code, 200)
        try:
            self.assertEqual(self._script("write", script, {"content": src}).status_code, 200)
            self._cfg(17, {"type": "output"})
            arm(script)
            write(1); write(1); write(0)
            self.assertEqual(self._wait_for_script_file(marker, "1 1\n1 0\n"), "1 1\n1 0\n")
            arm(script + " fast")
            write(1)
            self.assertEqual(self._wait_for_script_file(marker, "2 fast 1\n"), "2 fast 1\n")
            arm("on:" + script)
            write(0); write(1); write(0); write(1)
            self.assertEqual(self._wait_for_script_file(marker, "0 \n0 \n"), "0 \n0 \n")
            arm("off: " + script)
            write(1); write(0)
            self.assertEqual(self._wait_for_script_file(marker, "0 \n"), "0 \n")
            self._cfg(17, {"script": ""})
            reset()
            write(1); write(0)
            time.sleep(0.5)
            self.assertEqual(self._script("read", marker).json()["content"], "")
        finally:
            self._cfg(17, {"type": "remove"})
            for n in (script, marker):
                self._script("write", n, {"remove": True})

    def test_pin_script_missing_file_is_skipped(self):
        """A pin script whose file does not exist is accepted, and a change just logs a skip"""
        try:
            r = self._cfg(17, {"type": "output", "init": 0, "script": "test_ci_no_such_script.py"})
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(self.post("/gpio/write/17", headers=self.headers, json={"value": 1}).status_code, 200)
            deadline = time.time() + 5
            logs = ""
            while time.time() < deadline and "skipped test_ci_no_such_script.py 1" not in logs:
                time.sleep(0.1)
                logs = json.dumps(self.get("/logs", headers=self.headers).json())
            self.assertIn("skipped test_ci_no_such_script.py 1", logs)
            self.assertEqual(self.get("/gpio/read/17", headers=self.headers).json()["value"], 1)
        finally:
            self._cfg(17, {"type": "remove"})


def _load_main():
    """app.py's namespace without starting the server: everything above its last line."""
    repo_dir = os.path.dirname(os.path.abspath(__file__))
    mocks_dir = os.path.join(repo_dir, "test_mocks")
    if mocks_dir not in sys.path:
        sys.path.insert(0, mocks_dir)
    with open(os.path.join(repo_dir, "app.py")) as f:
        src = f.read().replace("\nmain()\n", "\n")
    ns = {"__name__": "app_under_test"}
    exec(compile(src, "app.py", "exec"), ns)
    return ns


class _FakeConn:
    """A socket stand-in: recv() hands out `chunks` in order, send() records what went out."""

    def __init__(self, chunks):
        self.chunks = list(chunks)
        self.sent = b""
        self.closed = False

    def settimeout(self, t):
        pass

    def setblocking(self, flag):
        pass

    def recv(self, n):
        return self.chunks.pop(0) if self.chunks else b""

    def send(self, data):
        self.sent += bytes(data)
        return len(data)

    def close(self):
        self.closed = True


class TestRequestReading(unittest.TestCase):
    """_recv_request / _parse_request / handle_request in-process, on a fake socket."""

    @classmethod
    def setUpClass(cls):
        cls.app = _load_main()

    def test_body_split_across_reads(self):
        body = json.dumps({"padding": "x" * 3000}).encode()
        head = b"POST /config/update HTTP/1.1\r\nContent-Length: %d\r\n\r\n" % len(body)
        conn = _FakeConn([head + body[:500]] + [body[i:i + 1024] for i in range(500, len(body), 1024)])
        got_head, got_body = self.app["_recv_request"](conn)
        self.assertEqual(got_head, head)
        self.assertEqual(bytes(got_body), body)

    def test_chunked_body_refused(self):
        head = b"POST /config/load HTTP/1.1\r\nTransfer-Encoding: chunked\r\n\r\n"
        self.assertIsNone(self.app["_recv_request"](_FakeConn([head])))

    def test_out_of_memory_answers_500(self):
        body = json.dumps({"padding": "x" * 2000}).encode()
        conn = _FakeConn([b"POST /config/update HTTP/1.1\r\nContent-Length: %d\r\n\r\n" % len(body), body])
        manager = type("Manager", (), {"log": lambda s, m: None})()
        ujson = self.app["ujson"]
        real_loads = ujson.loads

        def no_memory(*_args, **_kwargs):
            raise MemoryError

        ujson.loads = no_memory
        try:
            self.app["handle_request"](conn, manager)
        finally:
            ujson.loads = real_loads
        self.assertTrue(conn.sent.startswith(b"HTTP/1.1 500 "), conn.sent[:40])
        self.assertTrue(conn.closed)


class TestWifiWatchdog(unittest.TestCase):
    """WifiWatchdog on a fake clock, Wi-Fi link and gateway probe (no network)."""

    @classmethod
    def setUpClass(cls):
        cls.app = _load_main()

    def setUp(self):
        self.t = 1000
        self.gateway_up = True
        self.probes = self.reconnects = self.resets = 0
        wlan = type("Wlan", (), {"isconnected": lambda s: True})()
        manager = type("Manager", (), {"log": lambda s, m: None, "_flush_all": lambda s: None})()

        def probe(_):
            self.probes += 1
            return self.gateway_up

        def reconnect(_):
            self.reconnects += 1

        def reset():
            self.resets += 1

        self.dog = self.app["WifiWatchdog"](wlan, manager, probe=probe, reconnect=reconnect,
                                            reset=reset, now=lambda: self.t)
        self.probe_secs = self.app["_WIFI_PROBE_SECS"]
        self.reconnect_secs = self.app["_WIFI_RECONNECT_SECS"]

    def idle(self, seconds, busy=False):
        for _ in range(seconds):
            self.t += 1
            self.dog.tick(busy=busy)

    def test_no_probe_while_traffic_flows(self):
        for _ in range(3 * self.probe_secs):
            self.t += 1
            self.dog.tick()
            self.dog.traffic()
        self.assertEqual(self.probes, 0)

    def test_healthy_idle_probes_once_per_interval(self):
        self.idle(3 * self.probe_secs)
        self.assertEqual(self.probes, 3)
        self.assertEqual((self.reconnects, self.resets), (0, 0))

    def test_no_probe_while_a_pulse_is_pending(self):
        self.idle(3 * self.probe_secs, busy=True)
        self.assertEqual(self.probes, 0)

    def test_one_failure_does_not_reconnect(self):
        self.gateway_up = False
        self.idle(self.probe_secs)
        self.gateway_up = True
        self.idle(2 * self.probe_secs)
        self.assertEqual((self.reconnects, self.resets), (0, 0))

    def test_two_failures_reconnect_and_recover(self):
        self.gateway_up = False
        self.idle(2 * self.probe_secs)
        self.assertEqual(self.reconnects, 1)
        self.gateway_up = True
        self.idle(self.reconnect_secs + 5)
        self.assertEqual(self.resets, 0)

    def test_still_dead_after_reconnect_resets(self):
        self.gateway_up = False
        self.idle(2 * self.probe_secs + self.reconnect_secs)
        self.assertEqual(self.reconnects, 1)
        self.assertGreaterEqual(self.resets, 1)

    def test_traffic_during_reconnect_counts_as_recovered(self):
        self.gateway_up = False
        self.idle(2 * self.probe_secs)
        self.dog.traffic()
        self.idle(self.reconnect_secs + 5)
        self.assertEqual(self.resets, 0)



class TestJoinSurrogates(unittest.TestCase):
    """ujson leaves an escaped surrogate pair (\\ud83c\\udf21) as two characters; a script write
    joins them, so an emoji sent escaped is stored as UTF-8. CPython's json joins pairs itself, so
    the HTTP tests can't show this: the helper is called directly."""

    @classmethod
    def setUpClass(cls):
        cls.join = staticmethod(_load_main()["_join_surrogates"])

    def test_join_pairs(self):
        self.assertEqual(self.join("a \ud83c\udf21 b"), "a \U0001F321 b")

    def test_plain_text_untouched(self):
        s = "# 21.5 \u00b0C\r\nno final newline"
        self.assertIs(self.join(s), s)

    def test_lone_halves_kept(self):
        self.assertEqual(self.join("\ud83c x \udf21"), "\ud83c x \udf21")


class TestUpgrade(unittest.TestCase):
    """POST /upgrade's upgrade.lock, and upgrader.py run against a local release folder."""

    @classmethod
    def setUpClass(cls):
        import http.server
        import threading
        cls.repo_dir = os.path.dirname(os.path.abspath(__file__))
        cls.mocks_dir = os.path.join(cls.repo_dir, "test_mocks")
        sys.path[:0] = [cls.mocks_dir, cls.repo_dir]
        # app.py starts the server on its last line; load everything above it.
        with open(os.path.join(cls.repo_dir, "app.py")) as f:
            src = f.read().replace("\nmain()\n", "\n")
        cls.app = {"__name__": "app_under_test"}
        exec(compile(src, "app.py", "exec"), cls.app)
        cls.files = [list(item) for item in cls.app["UPGRADE_FILES"]]

        # The release: every UPGRADE_FILES entry, padded past its minimum size.
        cls.release = tempfile.mkdtemp(prefix="upgrade_release_")
        for name, kind, minimum in cls.files:
            body = b"M" + b"\x06" * minimum if kind == "mpy" else b"import new\n" + b"#" * minimum + b"\n"
            with open(os.path.join(cls.release, name), "wb") as f:
                f.write(body)
        release = cls.release

        class Handler(http.server.SimpleHTTPRequestHandler):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, directory=release, **kwargs)

            def log_message(self, *args):
                pass

        cls.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()
        cls.url = "http://127.0.0.1:%d/" % cls.httpd.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        shutil.rmtree(cls.release, ignore_errors=True)

    def setUp(self):
        self.board = tempfile.mkdtemp(prefix="upgrade_board_")
        self.addCleanup(shutil.rmtree, self.board, True)
        for name, kind, minimum in self.files:
            self.write(name, b"old " + name.encode())
        self.write("config.json", b'{"name": "kept"}')

    def write(self, name, data):
        with open(os.path.join(self.board, name), "wb") as f:
            f.write(data)

    def read(self, name):
        with open(os.path.join(self.board, name), "rb") as f:
            return f.read()

    def exists(self, name):
        return os.path.exists(os.path.join(self.board, name))

    def lock(self, url, attempt=0):
        self.write("upgrade.lock", json.dumps({"url": url, "files": self.files, "attempt": attempt}).encode())

    def run_upgrader(self):
        env = {k: v for k, v in os.environ.items() if k not in ("ESP32_PORT", "PICO_PORT")}
        env["PYTHONPATH"] = self.mocks_dir
        proc = subprocess.run([sys.executable, os.path.join(self.repo_dir, "upgrader.py")],
                              cwd=self.board, env=env, capture_output=True, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr.decode())   # machine.reset() is sys.exit(0)

    def result(self):
        return json.loads(self.read("upgrade-result.json"))

    def test_upgrade_writes_the_lock(self):
        """POST /upgrade leaves upgrade.lock with the release URL and files, and says upgrading"""
        manager = type("Manager", (), {"log": lambda s, m: None})()
        cwd = os.getcwd()
        os.chdir(self.board)
        try:
            ok, payload, status = self.app["_do_upgrade"](manager)
            with open("upgrade.lock") as f:
                job = json.load(f)
        finally:
            os.chdir(cwd)
        self.assertEqual((ok, payload, status), (True, {"status": "upgrading"}, 200))
        self.assertEqual(job, {"url": self.app["UPGRADE_BASE_URL"], "files": self.files, "attempt": 0})

    def test_upgrade_without_upgrader_is_refused(self):
        """A board without upgrader.mpy answers 500 and writes no lock"""
        os.remove(os.path.join(self.board, "upgrader.mpy"))
        manager = type("Manager", (), {"log": lambda s, m: None})()
        cwd = os.getcwd()
        os.chdir(self.board)
        try:
            ok, payload, status = self.app["_do_upgrade"](manager)
        finally:
            os.chdir(cwd)
        self.assertEqual((ok, status), (False, 500))
        self.assertIn("USB", payload["error"])
        self.assertFalse(self.exists("upgrade.lock"))

    def test_upgrader_installs_the_release(self):
        """The upgrader swaps in every file, keeps .backup copies, and removes the lock"""
        self.lock(self.url)
        self.run_upgrader()
        for name, kind, minimum in self.files:
            with open(os.path.join(self.release, name), "rb") as f:
                self.assertEqual(self.read(name), f.read(), name)
            self.assertEqual(self.read(name + ".backup"), b"old " + name.encode())
            self.assertFalse(self.exists(name + ".new"))
        self.assertFalse(self.exists("upgrade.lock"))
        self.assertTrue(self.result()["ok"])
        self.assertEqual(self.read("config.json"), b'{"name": "kept"}')

    def test_upgrader_retries_then_gives_up(self):
        """A failed download keeps the lock for the next boot; the third failure gives up"""
        self.lock(self.url + "missing/")
        for attempt in (1, 2):
            self.run_upgrader()
            job = json.loads(self.read("upgrade.lock"))
            self.assertEqual(job["attempt"], attempt)
            self.assertIn("app.mpy: HTTP 404", job["error"])
            self.assertFalse(self.exists("upgrade-result.json"))
        self.run_upgrader()
        self.assertFalse(self.exists("upgrade.lock"))
        result = self.result()
        self.assertFalse(result["ok"])
        self.assertIn("gave up after 3 attempts", result["message"])
        for name, kind, minimum in self.files:
            self.assertEqual(self.read(name), b"old " + name.encode())
            self.assertFalse(self.exists(name + ".new"))

    def test_upgrader_restores_a_file_lost_mid_swap(self):
        """A file left only as .backup (a reset mid-swap) is put back before the next try"""
        os.rename(os.path.join(self.board, "app.mpy"), os.path.join(self.board, "app.mpy.backup"))
        self.lock(self.url + "missing/")
        self.run_upgrader()
        self.assertEqual(self.read("app.mpy"), b"old app.mpy")

    def test_unreadable_lock_ends_the_upgrade(self):
        """A broken upgrade.lock is removed so the agent boots"""
        self.write("upgrade.lock", b"{not json")
        self.run_upgrader()
        self.assertFalse(self.exists("upgrade.lock"))
        self.assertFalse(self.result()["ok"])

    def test_result_logged_once_at_boot(self):
        """The agent logs upgrade-result.json on boot and deletes it"""
        lines = []
        manager = type("Manager", (), {"log": lambda s, m: lines.append(m)})()
        self.write("upgrade-result.json", b'{"ok": true, "message": "app.mpy replaced (attempt 1)"}')
        cwd = os.getcwd()
        os.chdir(self.board)
        try:
            self.app["_log_upgrade_result"](manager)
            self.app["_log_upgrade_result"](manager)
        finally:
            os.chdir(cwd)
        self.assertEqual(len(lines), 1)
        self.assertTrue(lines[0].startswith("[UPGRADE] Done, now " + self.app["VERSION"]))
        self.assertFalse(self.exists("upgrade-result.json"))



class TestMaxWrites(unittest.TestCase):
    """A pin's max limits only a write of 1: a write of 0 is never reverted by it."""
    GPIO = "15"

    @classmethod
    def setUpClass(cls):
        repo_dir = os.path.dirname(os.path.abspath(__file__))
        sys.path[:0] = [os.path.join(repo_dir, "test_mocks"), repo_dir]
        with open(os.path.join(repo_dir, "app.py")) as f:
            src = f.read().replace("\nmain()\n", "\n")
        cls.app = {"__name__": "app_under_test"}
        exec(compile(src, "app.py", "exec"), cls.app)

    def setUp(self):
        self.board = tempfile.mkdtemp(prefix="max_writes_")
        self.addCleanup(shutil.rmtree, self.board, True)
        cwd = os.getcwd()
        os.chdir(self.board)
        self.addCleanup(os.chdir, cwd)
        with open("config.json", "w") as f:
            json.dump({"api_key": "k", "name": "t"}, f)
        m = self.manager = self.app["GPIOManager"]()
        m.pin_configs[self.GPIO] = {"type": "output", "max": 0.3}
        self.pin = m.pins[self.GPIO] = self.app["machine"].Pin(int(self.GPIO), self.app["machine"].Pin.OUT)

    def test_max_limits_a_write_of_1(self):
        self.assertEqual(self.manager.write_pin(self.GPIO, 1).get("duration"), 0.3)
        self.assertEqual(len(self.manager._pending_reverts), 1)

    def test_max_limits_a_reversed_write_of_1(self):
        self.manager.pin_configs[self.GPIO]["reversed"] = True
        self.assertEqual(self.manager.write_pin(self.GPIO, 1).get("duration"), 0.3)

    def test_a_second_pulse_keeps_the_first_pulses_restore_level(self):
        # Two quick pulses (a double tap, a bridge retry): the revert puts back the level from
        # before the first, not the "on" the second one found.
        self.pin.value(0)
        self.manager.write_pin(self.GPIO, 1)
        self.manager.write_pin(self.GPIO, 1, 0.3)
        self.assertEqual(len(self.manager._pending_reverts), 1)
        self.assertEqual(self.manager._pending_reverts[0][3], 0)

    def test_max_never_limits_a_write_of_0(self):
        self.pin.value(1)
        self.assertNotIn("duration", self.manager.write_pin(self.GPIO, 0))
        self.assertEqual(self.manager._pending_reverts, [])

    def test_off_while_max_runs_stays_off(self):
        self.manager.write_pin(self.GPIO, 1)
        self.manager.write_pin(self.GPIO, 0)
        self.assertEqual(self.manager._pending_reverts, [])

    def test_an_explicit_duration_on_a_write_of_0_still_reverts(self):
        self.pin.value(1)
        self.assertEqual(self.manager.write_pin(self.GPIO, 0, 1).get("duration"), 1)
        self.assertEqual(len(self.manager._pending_reverts), 1)


class TestSchedule(unittest.TestCase):
    """scripts/schedule.txt: parsing, the next run on the clock, the main-loop tick, the write check."""
    DAY = 1767225600   # 2026-01-01 00:00 UTC

    @classmethod
    def setUpClass(cls):
        repo_dir = os.path.dirname(os.path.abspath(__file__))
        sys.path[:0] = [os.path.join(repo_dir, "test_mocks"), repo_dir]
        with open(os.path.join(repo_dir, "app.py")) as f:
            src = f.read().replace("\nmain()\n", "\n")
        cls.app = {"__name__": "app_under_test"}
        exec(compile(src, "app.py", "exec"), cls.app)

    def setUp(self):
        self.board = tempfile.mkdtemp(prefix="schedule_")
        self.addCleanup(shutil.rmtree, self.board, True)
        cwd = os.getcwd()
        os.chdir(self.board)
        self.addCleanup(os.chdir, cwd)
        with open("config.json", "w") as f:
            json.dump({"api_key": "k", "name": "t"}, f)
        ut = self.app["utime"]
        self.now, self.year = 0, 2000
        for name, fake in (("time", lambda: self.now),
                           ("localtime", lambda *a: (self.year, 1, 1, 0, 0, 0, 0, 1))):
            self.addCleanup(setattr, ut, name, getattr(ut, name))
            setattr(ut, name, fake)
        self.m = self.app["GPIOManager"]()
        self.runs = []

    def logs(self):
        return [line[20:] for line in self.m.get_logs()]   # without the time

    def load(self, text):
        os.makedirs("scripts", exist_ok=True)
        with open("scripts/schedule.txt", "w") as f:
            f.write(text)
        self.m.load_schedule()
        self.m._run_job = lambda job: self.runs.append(job[1])

    def tick(self, now=None, year=None):
        if now is not None: self.now = now - self.app["_EPOCH"]
        if year is not None: self.year = year
        self.m.process_schedule()

    def test_parse(self):
        jobs, tz, errors = self.app["_parse_schedule"](
            "tz +02:00\n# a comment\n\n5 a.py\n30s b.py fast  # every 30 s\n2h c.py\n1d d.py\n07:30 e.py on\n")
        self.assertEqual(errors, [])
        self.assertEqual(tz, 7200)
        self.assertEqual(jobs, [(("every", 300), "a.py", []), (("every", 30), "b.py", ["fast"]),
                                (("every", 7200), "c.py", []), (("every", 86400), "d.py", []),
                                (("at", 27000), "e.py", ["on"])])

    def test_parse_errors(self):
        parse = self.app["_parse_schedule"]
        for text, err in (("5", "line 1: a script name is missing"),
                          ("5x a.py", "line 1: 5x is not a number with s, m, h or d, or HH:MM"),
                          ("9s a.py", "line 1: the shortest interval is 10s"),
                          ("24:00 a.py", "line 1: 24:00 is not a time of day"),
                          ("5 .a.py", "line 1: .a.py is not a script name"),
                          ("5 a.py b-c", "line 1: script args must be letters and digits only"),
                          ("tz 2", "line 1: tz must be like +02:00"),
                          ("tz +1\ntz +2", "line 2: a second tz line")):
            self.assertEqual(parse(text)[2][:1], [err], text)
        self.assertEqual(parse("\n".join(["5 a.py"] * 21))[2], ["line 21: over 20 jobs"])

    def test_next_run_on_the_clock(self):
        nx, D = self.app["_schedule_next"], self.DAY
        self.assertEqual(nx(("every", 300), D + 301, 0), D + 600)
        self.assertEqual(nx(("every", 420), D + 86200, 0), D + 86400)   # 7m: midnight, not 00:02
        self.assertEqual(nx(("every", 172800), D + 10, 0), D + 172800)  # 2d: every other day from 1970
        self.assertEqual(nx(("at", 27000), D, 7200), D + 27000 - 7200)   # 07:30 at +02:00 is 05:30 UTC

    def test_runs_on_the_clock(self):
        self.load("5 a.py\n")
        for t in (1, 299, 300, 301, 599, 600):
            self.tick(now=self.DAY + t, year=2026)
        self.assertEqual(self.runs, ["a.py", "a.py"])

    def test_every_n_from_start_until_the_clock_is_set(self):
        self.load("10s a.py\n07:30 b.py\n")   # time() counts from start until NTP sets the clock
        for t in (0, 9, 10, 15, 20):
            self.tick(now=1000 + t)
        self.assertEqual(self.runs, ["a.py", "a.py"])
        self.assertIn("[Schedule] b.py waits for the clock to be set", self.logs())
        for t in (5, 9, 10):   # the clock is set: next at :10, on the clock
            self.tick(now=self.DAY + t, year=2026)
        self.assertEqual(self.runs, ["a.py", "a.py", "a.py"])

    def test_one_due_job_per_pass(self):
        self.load("5 a.py\n5 b.py\n")
        self.tick(now=self.DAY + 1, year=2026)
        self.tick(now=self.DAY + 300)
        self.assertEqual(self.runs, ["a.py"])
        self.tick()
        self.assertEqual(self.runs, ["a.py", "b.py"])

    def test_the_clock_going_back_lines_jobs_up_again(self):
        self.load("5 a.py\n")
        self.tick(now=self.DAY + 1000, year=2026)
        self.tick(now=self.DAY + 10)    # back 990 s: next at :300, not at 1200
        self.tick(now=self.DAY + 300)
        self.assertEqual(self.runs, ["a.py"])

    def test_write_refuses_a_bad_schedule(self):
        with self.assertRaises(self.app["ScriptError"]) as c:
            self.m.write_script("schedule.txt", {"content": "5 a.py\n5x b.py\n"})
        self.assertEqual((c.exception.status, str(c.exception)), (400, "line 2: 5x is not a number with s, m, h or d, or HH:MM"))
        self.assertFalse(os.path.exists("scripts/schedule.txt"))

    def test_write_and_remove_reload_the_schedule(self):
        self.m.write_script("schedule.txt", {"content": "1h a.py\n"})
        self.assertEqual([j[1] for j in self.m._sched], ["a.py"])
        self.m.write_script("schedule.txt", {"remove": True})
        self.assertEqual(self.m._sched, [])

    def test_a_bad_line_at_start_is_skipped(self):
        self.load("5 a.py\n5x b.py\n")
        self.assertEqual([j[1] for j in self.m._sched], ["a.py"])
        self.assertIn("[Schedule] skipped line 2: 5x is not a number with s, m, h or d, or HH:MM", self.logs())

    def test_a_run_logs_its_output(self):
        os.makedirs("scripts", exist_ok=True)
        for name, body in (("t.py", "def read(*a):\n    return 23.5\n"), ("q.py", "def read(*a):\n    return None\n")):
            with open("scripts/" + name, "w") as f:
                f.write(body)
            self.m._run_job([("every", 60), name, [], 0, False])
        logs = self.logs()
        self.assertIn("[Schedule] t.py → 23.5", logs)
        self.assertIn("[Schedule] q.py ran", logs)

    def test_a_script_that_reset_the_board_today_is_skipped(self):
        self.m._sched_skip, self.m._sched_skip_day = "t.py", self.app["_today"]()
        self.m._run_job([("every", 60), "t.py", [], 0, False])
        self.assertIn("[Schedule] t.py skipped: it reset the board today", self.logs())


class TestWebhookValue(unittest.TestCase):
    """A watched pin's webhook carries the value read when it changed, an older event's retry never
    follows a newer one, and an edge dropped by the debounce sends one more event with the final value."""

    @classmethod
    def setUpClass(cls):
        repo_dir = os.path.dirname(os.path.abspath(__file__))
        sys.path[:0] = [os.path.join(repo_dir, "test_mocks"), repo_dir]
        with open(os.path.join(repo_dir, "app.py")) as f:
            src = f.read().replace("\nmain()\n", "\n")
        cls.app = {"__name__": "app_under_test"}
        exec(compile(src, "app.py", "exec"), cls.app)

    def setUp(self):
        self.board = tempfile.mkdtemp(prefix="webhook_value_")
        self.addCleanup(shutil.rmtree, self.board, True)
        cwd = os.getcwd()
        os.chdir(self.board)
        self.addCleanup(os.chdir, cwd)
        with open("config.json", "w") as f:
            json.dump({"api_key": "k", "name": "t", "notifications": {"webhook": "http://hook/test"}}, f)
        m = self.manager = self.app["GPIOManager"]()
        m.pin_configs["15"] = {"type": "input", "watched": True}
        self.pin = m.pins["15"] = self.app["machine"].Pin(int("15"))
        m.watches["15"] = True
        self.sent, self.fail = [], False
        test = self

        class Sender:
            def send(self, url, payload, key):
                if test.fail:
                    raise OSError("down")
                test.sent.append(dict(payload))
        m._webhook_sender = Sender()

    def pin_events(self):
        return [e for e in self.manager._webhook_queue if e[0] == "15"]

    def test_value_is_the_one_read_when_the_pin_changed(self):
        self.pin.value(1)
        self.manager._trigger_webhook("15")
        self.pin.value(0)                      # changed again before the loop sends it
        self.manager.process_webhooks()
        self.assertEqual(self.sent[-1]["value"], 1)

    def test_retry_of_an_older_event_is_dropped(self):
        self.pin.value(1)
        self.manager._trigger_webhook("15")
        self.fail = True
        self.manager.process_webhooks()        # fails: a retry is queued for later
        self.assertEqual([e[1] for e in self.pin_events()], [1])
        self.pin.value(0)
        self.manager._trigger_webhook("15")       # the newer event replaces that retry
        self.assertEqual([(e[1], e[5]) for e in self.pin_events()], [(0, 0)])
        self.manager.process_webhooks()        # fails too, and is retried with its own value
        self.assertEqual([(e[1], e[5]) for e in self.pin_events()], [(1, 0)])

    def test_failed_event_is_not_retried_after_a_newer_one(self):
        m = self.manager
        self.pin.value(1)
        m._trigger_webhook("15")
        self.pin.value(0)
        m._trigger_webhook("15")                  # both wait, oldest first
        self.fail = True
        m.process_webhooks()                   # the older one fails while the newer one waits
        self.assertEqual([(e[1], e[5]) for e in self.pin_events()], [(0, 0)])

    def test_dropped_edge_sends_the_final_value(self):
        m = self.manager
        self.pin.value(1)
        m._on_watch_trigger("15")                 # sent: value 1
        self.pin.value(0)
        m._on_watch_trigger("15")                 # inside the debounce window: dropped
        self.assertEqual([e[5] for e in self.pin_events()], [1])
        m._script_recheck["15"] = self.app["utime"].ticks_add(self.app["utime"].ticks_ms(), -1)
        m.process_scripts()                    # the window is over: the pin reads 0
        self.assertEqual([e[5] for e in self.pin_events()], [1, 0])

    def test_no_extra_event_when_the_value_came_back(self):
        m = self.manager
        self.pin.value(1)
        m._on_watch_trigger("15")
        m._on_watch_trigger("15")                 # dropped, but the pin still reads 1
        m._script_recheck["15"] = self.app["utime"].ticks_add(self.app["utime"].ticks_ms(), -1)
        m.process_scripts()
        self.assertEqual([e[5] for e in self.pin_events()], [1])


class TestAgentBlockCache(unittest.TestCase):
    """The agent block reads mac and SSID once, and sets config_updated on each config write."""

    @classmethod
    def setUpClass(cls):
        repo_dir = os.path.dirname(os.path.abspath(__file__))
        sys.path[:0] = [os.path.join(repo_dir, "test_mocks"), repo_dir]
        # app.py starts the server on its last line; load everything above it.
        with open(os.path.join(repo_dir, "app.py")) as f:
            src = f.read().replace("\nmain()\n", "\n")
        cls.app = {"__name__": "app_under_test"}
        exec(compile(src, "app.py", "exec"), cls.app)

    def test_ram_and_flash_follow_serial(self):
        """ram and flash (0.9.70+) are the chip's sizes, after serial in the agent block"""
        info = self.manager._agent_info()
        self.assertEqual(list(info)[:6], ["platform", "os", "host", "serial", "ram", "flash"])
        self.assertIn(info["ram"], ("264KB", "520KB"))

    def setUp(self):
        self.board = tempfile.mkdtemp(prefix="agent_block_")
        self.addCleanup(shutil.rmtree, self.board, True)
        cwd = os.getcwd()
        os.chdir(self.board)
        self.addCleanup(os.chdir, cwd)
        with open("config.json", "w") as f:
            json.dump({"api_key": "k", "name": "t"}, f)
        old = time.time() - 3 * 86400
        os.utime("config.json", (old, old))
        self.manager = self.app["GPIOManager"]()

        calls = self.calls = []
        test = self

        class CountingWLAN(self.app["network"].WLAN):
            def config(self, param):
                calls.append(param)
                return super().config(param)

            def isconnected(self):
                return test.connected

        self.connected = True
        network = self.app["network"]
        real = network.WLAN
        network.WLAN = CountingWLAN
        self.addCleanup(setattr, network, "WLAN", real)

    def test_mac_and_ssid_read_once(self):
        """Two agent blocks cost one mac and one SSID read; a reconnect reads the SSID again"""
        first = self.manager._agent_info()
        second = self.manager._agent_info()
        self.assertEqual(first["mac"], second["mac"])
        self.assertTrue(first["mac"])
        self.assertEqual(first["wifi"], "TestWiFi")
        self.assertEqual(self.calls.count("mac"), 1)
        self.assertEqual(len([c for c in self.calls if c in ("essid", "ssid")]), 1)
        self.connected = False
        self.assertEqual(self.manager._agent_info()["wifi"], "")
        self.connected = True
        self.assertEqual(self.manager._agent_info()["wifi"], "TestWiFi")
        self.assertEqual(len([c for c in self.calls if c in ("essid", "ssid")]), 2)
        self.assertEqual(self.calls.count("mac"), 1)

    def test_config_updated_follows_writes(self):
        """config_updated starts at the file's time and moves when the agent writes the config"""
        boot = self.manager._agent_info()["config_updated"]
        self.assertEqual(boot, self.manager._config_stamp(os.stat("config.json")[8]))
        self.manager.config["name"] = "renamed"
        self.manager._save_config()
        self.assertEqual(self.manager._agent_info()["config_updated"], boot, "unchanged until the flush")
        self.manager._flush_config()
        flushed = self.manager._agent_info()["config_updated"]
        self.assertNotEqual(flushed, boot)
        self.assertEqual(flushed, self.manager._config_stamp(os.stat("config.json")[8]))
        self.manager._config_time = boot
        self.manager.load_config({"name": "loaded"})
        self.assertEqual(self.manager._agent_info()["config_updated"], self.manager._config_stamp(os.stat("config.json")[8]))


class TestNtpRetry(unittest.TestCase):
    """NTP is retried until the clock is set, and uptime survives the clock's jump."""

    @classmethod
    def setUpClass(cls):
        repo_dir = os.path.dirname(os.path.abspath(__file__))
        sys.path[:0] = [os.path.join(repo_dir, "test_mocks"), repo_dir]
        # app.py starts the server on its last line; load everything above it.
        with open(os.path.join(repo_dir, "app.py")) as f:
            src = f.read().replace("\nmain()\n", "\n")
        cls.app = {"__name__": "app_under_test"}
        exec(compile(src, "app.py", "exec"), cls.app)

    def setUp(self):
        self.clock = [946684800 + 600]   # 2000-01-01 00:10, a board whose clock was never set
        clock = self.clock

        class FakeTime:
            @staticmethod
            def time():
                return clock[0]

            @staticmethod
            def ticks_ms():
                return 12345

        for name, value in (("utime", FakeTime), ("_BOOT_TIME", clock[0] - 600)):
            self.addCleanup(self.app.__setitem__, name, self.app[name])
            self.app[name] = value
        self.addCleanup(self.app.__setitem__, "sync_time", self.app["sync_time"])
        self.lines = []
        self.manager = type("Manager", (), {"log": lambda s, m: self.lines.append(m)})()

    def test_failed_attempt_retries_later(self):
        """No answer from NTP: try again later, uptime untouched"""
        self.app["sync_time"] = lambda: False
        self.assertEqual(self.app["_retry_ntp"](self.manager), 12345)
        self.assertEqual(self.clock[0] - self.app["_BOOT_TIME"], 600)
        self.assertEqual(self.lines, [])

    def test_clock_set_keeps_uptime(self):
        """The clock jumps 26 years when NTP answers; uptime stays 10 minutes and retries stop"""
        def sync():
            self.clock[0] += 26 * 365 * 86400
            return True
        self.app["sync_time"] = sync
        self.assertIsNone(self.app["_retry_ntp"](self.manager))
        self.assertEqual(self.clock[0] - self.app["_BOOT_TIME"], 600)
        self.assertEqual(self.lines, ["[BOOT] Clock set over NTP"])
        self.assertEqual(self.app["_format_uptime"](self.clock[0] - self.app["_BOOT_TIME"]), "10m")


class TestPinScripts(unittest.TestCase):
    """Pin script triggers, in-process on the mocked machine: an input edge is simulated through the
    pin's irq handler, and the queue the main loop drains is read directly."""

    @classmethod
    def setUpClass(cls):
        cls.app = _load_main()

    def setUp(self):
        self.board = tempfile.mkdtemp(prefix="pin_scripts_")
        self.addCleanup(shutil.rmtree, self.board, True)
        cwd = os.getcwd()
        os.chdir(self.board)
        self.addCleanup(os.chdir, cwd)
        with open("config.json", "w") as f:
            json.dump({"api_key": "k", "name": "t"}, f)
        self.app["machine"].Pin._pins.clear()
        self.manager = self.app["GPIOManager"]()

    def cfg(self, gpio, **update):
        return self.manager.config_pin(str(gpio), update)

    def edge(self, gpio, level):
        pin = self.manager.pins[str(gpio)]
        pin.value(level)
        pin.irq_handler(pin)

    def test_output_runs_on_a_real_change_only(self):
        self.cfg(17, type="output", init=0, script="relay.py")
        for v in (1, 1, 0):
            self.manager.write_pin("17", v)
        self.assertEqual(self.manager._script_queue, [("17", "relay.py", ["1"]), ("17", "relay.py", ["0"])])

    def test_on_and_off_prefixes_run_one_way_and_send_no_value(self):
        self.cfg(17, type="output", init=0, script="on: relay.py fast")
        self.manager.write_pin("17", 1)
        self.manager.write_pin("17", 0)
        self.assertEqual(self.manager._script_queue, [("17", "relay.py", ["fast"])])
        self.manager._script_queue.clear()
        self.cfg(17, script="off:relay.py")
        self.manager.write_pin("17", 1)
        self.manager.write_pin("17", 0)
        self.assertEqual(self.manager._script_queue, [("17", "relay.py", [])])

    def test_duration_revert_queues_the_script(self):
        self.cfg(17, type="output", init=0, script="relay.py")
        self.manager.write_pin("17", 1, 0.2)
        time.sleep(0.4)
        self.manager.process_reverts()
        self.assertEqual(self.manager._script_queue, [("17", "relay.py", ["1"]), ("17", "relay.py", ["0"])])

    def test_output_at_boot_starts_from_what_the_agent_knows(self):
        q = self.manager._script_queue
        self.cfg(18, type="output", init=1, script="on:relay.py")   # powers on LOW: init 1 is a change to on
        self.assertEqual(q, [("18", "relay.py", [])])
        q.clear()
        self.manager.status["19"] = 1                               # init "last" restores the saved 1: no change
        self.cfg(19, type="output", init="last", script="on:relay.py")
        self.assertEqual(self.manager.get_pin_info("19")["value"], 1)
        self.assertEqual(q, [])
        self.cfg(20, type="output", init="last", script="on:relay.py")   # nothing saved: starts at 0
        self.assertEqual(q, [])
        self.manager.write_pin("20", 1)
        self.assertEqual(q, [("20", "relay.py", [])])

    def test_a_reconfigured_output_keeps_its_level(self):
        # Read from the pin, so it holds even when the level was never saved (an init, no write since)
        for gpio, rev in ((16, False), (17, True)):
            self.cfg(gpio, type="output", reversed=rev, init=1)
            self.manager.status.pop(str(gpio), None)
            self.cfg(gpio, watched=True, init=None)
            self.assertEqual(self.manager.get_pin_info(str(gpio))["value"], 1, (gpio, rev))

    def test_a_config_load_keeps_each_output_level(self):
        self.cfg(16, type="output", script="on:relay.py")
        self.cfg(17, type="output", reversed=True)
        self.manager.write_pin("16", 1)
        self.manager.write_pin("17", 1)
        self.manager._script_queue.clear()
        self.manager.load_config(self.manager.get_config())
        self.assertEqual(self.manager.get_pin_info("16")["value"], 1)
        self.assertEqual(self.manager.get_pin_info("17")["value"], 1)
        self.assertEqual(self.manager._script_queue, [])   # keeping the level runs no "on" script

    def test_a_plain_restart_starts_outputs_as_a_boot_does(self):
        # /restart reloads in place: an output with no init comes back at logical 0, as on a Pi,
        # and one with init "last" comes back at its saved level
        self.cfg(16, type="output", reversed=True)
        self.cfg(17, type="output", init="last")
        self.manager.write_pin("16", 1)
        self.manager.write_pin("17", 1)
        self.manager._flush_all()
        self.manager._reload()
        self.assertEqual(self.manager.get_pin_info("16")["value"], 0)
        self.assertEqual(self.manager.pins["16"].value(), 1)   # reversed: line high, relay off
        self.assertEqual(self.manager.get_pin_info("17")["value"], 1)

    def test_a_pin_that_becomes_an_output_starts_at_0(self):
        self.cfg(16, type="input", pullup="up")
        self.cfg(16, type="output")
        self.assertEqual(self.manager.get_pin_info("16")["value"], 0)

    def test_a_reversed_output_with_no_init_starts_off(self):
        # Claimed at logical 0 (a high line), so an active-low relay stays off and its "on" script never runs
        self.cfg(16, type="output", reversed=True, script="on:relay.py")
        self.assertEqual(self.manager.get_pin_info("16")["value"], 0)
        self.assertEqual(self.manager.pins["16"].value(), 1)
        self.assertEqual(self.manager._script_queue, [])

    def test_input_edge_queues_the_script_without_a_watch(self):
        self.cfg(21, type="input", script="relay.py")
        self.assertFalse(self.manager.watches.get("21"))
        self.assertIsNotNone(self.manager.pins["21"].irq_handler)   # edges are heard for the script alone
        self.assertEqual(self.manager._script_queue, [])
        hooks = []
        self.manager._trigger_webhook = lambda gpio: hooks.append(gpio)
        self.edge(21, 1)
        self.manager._last_watch_ms.clear()
        self.edge(21, 0)
        self.assertEqual(self.manager._script_queue, [("21", "relay.py", ["1"]), ("21", "relay.py", ["0"])])
        self.assertEqual(hooks, [])                                 # no watch: no webhook

    def test_input_is_compared_with_its_init_at_boot(self):
        self.cfg(22, type="input", init=1, script="on:relay.py")    # idle reads 0, init says 1
        self.assertEqual(self.manager._script_queue, [])            # a change to 0 is not an "on"
        self.cfg(26, type="input", init=0, script="relay.py")       # as expected: nothing
        self.assertEqual(self.manager._script_queue, [])
        self.cfg(27, type="input", init=1, script="off:relay.py")   # idle 0 against init 1: a change to off
        self.assertEqual(self.manager._script_queue, [("27", "relay.py", [])])

    def test_a_script_set_later_is_measured_from_the_current_value(self):
        self.cfg(21, type="input")
        self.manager.pins["21"].value(1)           # the pin changed while it had no script
        self.cfg(21, script="relay.py")
        self.assertEqual(self.manager._script_queue, [])   # setting the script runs nothing
        self.edge(21, 0)                           # a real edge afterwards does
        self.assertEqual(self.manager._script_queue, [("21", "relay.py", ["0"])])

    def test_setting_a_script_with_reversed_is_not_run_by_the_setup(self):
        self.cfg(17, type="output", init=0)
        self.manager.write_pin("17", 0)
        self.cfg(17, reversed=True, script="relay.py")   # the pin is set up again with the new reversed
        self.assertEqual(self.manager._script_queue, [])

    def test_a_debounced_edge_is_read_again(self):
        self.cfg(21, type="input", script="relay.py")
        ran = []
        self.manager.run_script = lambda name, body: ran.append(body["args"]) or {"exit_code": 0}
        self.edge(21, 1)                                            # goes to 1: queued
        self.edge(21, 0)                                            # back to 0 inside the debounce window: dropped now
        self.assertEqual(len(self.manager._script_queue), 1)
        time.sleep(0.4)                                             # and read again after it
        self.manager.process_scripts()
        self.manager.process_scripts()
        self.assertEqual(ran, [["1"], ["0"]])

    def test_queue_is_capped_and_runs_one_per_call(self):
        self.cfg(17, type="output", init=0, script="relay.py")
        for i in range(12):
            self.manager.write_pin("17", (i + 1) % 2)
        self.assertEqual(len(self.manager._script_queue), self.app["_SCRIPT_QUEUE_MAX"])
        ran = []
        self.manager.run_script = lambda name, body: ran.append(body["args"]) or {"exit_code": 0}
        self.manager.process_scripts()
        self.assertEqual(len(ran), 1)
        self.assertEqual(len(self.manager._script_queue), self.app["_SCRIPT_QUEUE_MAX"] - 1)

    def test_a_missing_script_is_skipped_and_logged(self):
        self.cfg(17, type="output", init=0, script="no_such_script.py")
        self.manager.write_pin("17", 1)
        self.manager.process_scripts()
        self.assertEqual(self.manager._script_queue, [])
        self.assertTrue(any("skipped no_such_script.py 1" in line for line in self.manager.get_logs()))

    def test_config_is_validated_and_stored_canonical(self):
        self.assertEqual(self.cfg(17, type="output", script="On:  relay.py  fast")["script"], "on:relay.py fast")
        for bad in ("../x.py", "x/y.py", ".h.py", "r.py a-b", "on:", "a" * 33, "-x.py"):
            with self.assertRaises(ValueError, msg=bad):
                self.cfg(17, script=bad)
        self.assertEqual(self.manager.get_pin_info("17")["script"], "on:relay.py fast")
        self.assertNotIn("script", self.cfg(17, script=""))
        self.assertEqual(self.cfg(17, script=7)["script"], "7")
        self.assertNotIn("script", self.cfg(17, type="gnd"))

    # --- script_timeout (0.9.70+): a timer resets the board past the limit, and a script that
    # did so today skips its boot runs ---
    def test_script_timeout_setting_defaults_and_clamps(self):
        st = lambda: self.manager.get_config()["settings"]["script_timeout"]
        self.assertEqual(st(), 20)
        for sent, kept in ((900, 600), (-5, 0), (0, 0), (45, 45)):
            self.manager.update_config({"script_timeout": sent})
            self.assertEqual(st(), kept)
        self.manager.update_config({"settings": {"script_timeout": 30}})
        self.assertEqual(st(), 30)

    def test_timer_notes_the_script_and_resets(self):
        timers = []
        real = self.app["machine"].Timer
        class Spy(real):
            def init(s, period=1000, mode=None, callback=None):
                timers.append([period, callback, False])
            def deinit(s):
                timers[-1][2] = True
        self.app["machine"].Timer = Spy
        self.addCleanup(setattr, self.app["machine"], "Timer", real)
        os.mkdir("scripts")
        with open("scripts/slow.py", "w") as f:
            f.write("result = 'ok'\n")
        self.manager.update_config({"script_timeout": 7})          # not yet on flash (written every 2 s)
        self.assertEqual(self.manager.run_script("slow.py", {})["output"], "ok")
        self.assertEqual(timers[0][0], 7000)
        self.assertTrue(timers[0][2])                               # stopped once the script ended
        with self.assertRaises(SystemExit):                         # the mock machine.reset()
            timers[0][1](None)
        with open("script-timeout.json") as f:
            self.assertEqual(json.load(f), {"script": "slow.py", "date": self.app["_today"]()})
        with open("config.json") as f:                              # saved before the reset
            self.assertEqual(json.load(f)["settings"]["script_timeout"], 7)
        self.manager.update_config({"script_timeout": 0})
        self.manager.run_script("slow.py", {})
        self.assertEqual(len(timers), 1)                            # 0: no timer, no limit

    def test_boot_skips_a_script_that_timed_out_today(self):
        with open("config.json", "w") as f:
            json.dump({"api_key": "k", "gpios": {"18": {"type": "output", "init": 1, "script": "on:relay.py"}}}, f)
        with open("script-timeout.json", "w") as f:
            json.dump({"script": "relay.py", "date": self.app["_today"]()}, f)
        m = self.app["GPIOManager"]()
        self.assertEqual(m._script_queue, [])
        self.assertTrue(os.path.exists("script-timeout.json"))
        m.write_pin("18", 0)
        m.write_pin("18", 1)                                        # after boot it runs again
        self.assertEqual(m._script_queue, [("18", "relay.py", [])])
        with open("script-timeout.json", "w") as f:
            json.dump({"script": "relay.py", "date": "2000-01-01"}, f)
        m = self.app["GPIOManager"]()
        self.assertEqual(m._script_queue, [("18", "relay.py", [])])
        self.assertFalse(os.path.exists("script-timeout.json"))     # a note from another day is dropped


if __name__ == "__main__":
    unittest.main(verbosity=2)
