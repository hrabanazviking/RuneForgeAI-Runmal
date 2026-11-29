#!/usr/bin/env python3
"""RAG-04 real proof: the webface write door, over HTTP, with restart persistence.

Serves a REAL pair (engine + webface) FROM THIS WORKTREE on scratch
ports with a SCRATCH data dir - the standing pair is never touched.
The panel's own road is driven throughout: the human registers on
the webface, and every RAG act goes through the webface session
roads (/webface/characters/{id}/rag/...) that the Memory tab's RAG
panel itself calls, which proxy the RAG-04 engine routes with the
engine credential server-side. (Character creation uses the engine
road directly with the scratch pair's own bearer credential - the
panel's character picker reads that same list.)

Steps: register/login -> create character -> POST a distinctive
document via the panel road -> GET search via the panel road (hit
found, signal paths shown) -> DELETE via the panel road -> search
no longer finds it -> POST a second document -> RESTART both
processes -> GET search again: the second document is still found
(persistence from disk across restart).

No embedding profile is configured in the scratch pair, so Vector A
honestly reports not configured / degraded; FTS + Vector B carry
the searches. Every step prints a PASS line with its HTTP status.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from pathlib import Path

import httpx

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))

DOC_ONE = ("The harbourmaster keeps a brass astrolabe hidden beneath "
           "the floorboards of the tide-watch hut, wrapped in "
           "oilcloth beside a bundle of pencilled charts.")
DOC_TWO = ("The quartermaster stores three kegs of salted lamprey "
           "behind the sail loft ladder, under a canvas marked "
           "with a chalk gull.")
CARD = {"spec": "chara_card_v2", "spec_version": "2.0",
        "data": {"name": "RAG04 Proof Character", "description": "scratch",
                 "personality": "", "scenario": "", "first_mes": "",
                 "mes_example": "", "creator_notes": "", "system_prompt": "",
                 "post_history_instructions": "", "alternate_greetings": [],
                 "tags": [], "creator": "rag04-proof", "character_version": "",
                 "extensions": {}}}


def wait_health(url: str, seconds: int = 60) -> bool:
    deadline = time.time() + seconds
    while time.time() < deadline:
        try:
            if httpx.get(url, timeout=2.0).status_code == 200:
                return True
        except httpx.HTTPError:
            pass
        time.sleep(0.5)
    return False


class Pair:
    def __init__(self, args):
        self.args = args
        self.procs: list[subprocess.Popen] = []

    def start(self):
        args = self.args
        env = dict(os.environ)
        env["RUNMAL_DATA_DIR"] = str(args.data_dir)
        env["PYTHONPATH"] = str(REPO / "src")
        engine = subprocess.Popen(
            [args.python, "-m", "runmal", "serve", "--host", "127.0.0.1",
             "--port", str(args.engine_port)],
            cwd=REPO, env=env, stdout=open(args.data_dir / "engine.log", "ab"),
            stderr=subprocess.STDOUT)
        self.procs.append(engine)
        if not wait_health(f"http://127.0.0.1:{args.engine_port}/healthz"):
            raise SystemExit("engine did not answer /healthz")
        webface = subprocess.Popen(
            [args.python, "-m", "runmal.webface", "--host", "127.0.0.1",
             "--port", str(args.webface_port),
             "--engine-url", f"http://127.0.0.1:{args.engine_port}",
             "--data-dir", str(args.webface_dir),
             "--engine-data-dir", str(args.data_dir)],
            cwd=REPO, env=env, stdout=open(args.data_dir / "webface.log", "ab"),
            stderr=subprocess.STDOUT)
        self.procs.append(webface)
        if not wait_health(f"http://127.0.0.1:{args.webface_port}/"):
            raise SystemExit("webface did not answer /")

    def stop(self):
        for proc in self.procs:
            proc.terminate()
        for proc in self.procs:
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
        self.procs = []


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--data-dir", type=Path,
                    default=Path.home() / "rag-tmp" / "rag04-proof-data")
    ap.add_argument("--engine-port", type=int, default=18304)
    ap.add_argument("--webface-port", type=int, default=18305)
    ap.add_argument("--python", default=sys.executable)
    args = ap.parse_args()
    args.webface_dir = args.data_dir / "webface"
    args.data_dir.mkdir(parents=True, exist_ok=True)
    args.webface_dir.mkdir(parents=True, exist_ok=True)
    pair = Pair(args)
    web = f"http://127.0.0.1:{args.webface_port}"
    eng = f"http://127.0.0.1:{args.engine_port}"
    try:
        pair.start()
        print(f"pair up: engine :{args.engine_port}, webface :{args.webface_port}, "
              f"data {args.data_dir}")
        credential = (args.data_dir / "local_credential").read_text().strip()
        bearer = {"Authorization": f"Bearer {credential}"}
        with httpx.Client(base_url=web, follow_redirects=False, trust_env=False) as c:
            r = c.post("/register", data={"username": "volmarr", "password": "long-enough-1"})
            assert r.status_code in (200, 303), r.status_code
            print(f"PASS register/login owner on webface (status {r.status_code})")
            r = httpx.post(f"{eng}/api/v1/characters", json={"card": CARD},
                           headers=bearer, trust_env=False)
            assert r.status_code in (200, 201), (r.status_code, r.text)
            char_id = r.json()["id"]
            print(f"PASS create character via engine road (status {r.status_code}) id={char_id}")
            road = f"/webface/characters/{char_id}/rag/documents"
            r = c.get(road)
            assert r.status_code == 200, (r.status_code, r.text)
            words = r.json()["embedding_words"]
            print(f"PASS panel provider words (status 200): {words}")
            r = c.post(road, json={"text": DOC_ONE, "title": "Astrolabe note"})
            assert r.status_code == 201, (r.status_code, r.text)
            doc_one = r.json()["document"]["id"]
            print(f"PASS POST document one via panel road (status 201) id={doc_one} "
                  f"words={r.json()['words']}")
            r = c.get(f"/webface/characters/{char_id}/rag/search",
                      params={"q": "astrolabe floorboards"})
            assert r.status_code == 200, (r.status_code, r.text)
            found = r.json()
            assert found["hits"] and found["hits"][0]["document_id"] == doc_one, found
            print(f"PASS GET search via panel road (status 200): hit paths="
                  f"{found['hits'][0]['paths']} degraded={found['degraded']} "
                  f"line={found['lines'][0]}")
            r = c.delete(f"{road}/{doc_one}")
            assert r.status_code == 200, (r.status_code, r.text)
            print(f"PASS DELETE document one via panel road (status 200): {r.json()['words']}")
            r = c.get(f"/webface/characters/{char_id}/rag/search",
                      params={"q": "astrolabe floorboards"})
            assert r.status_code == 200 and r.json()["hits"] == [], r.text
            print("PASS search after delete finds nothing (status 200, 0 hits)")
            r = c.post(road, json={"text": DOC_TWO, "title": "Lamprey kegs"})
            assert r.status_code == 201, (r.status_code, r.text)
            doc_two = r.json()["document"]["id"]
            print(f"PASS POST document two via panel road (status 201) id={doc_two}")
        pair.stop()
        print("pair stopped for restart")
        pair.start()
        print("pair restarted from the same scratch data dir")
        with httpx.Client(base_url=web, follow_redirects=False, trust_env=False) as c:
            r = c.post("/login", data={"username": "volmarr", "password": "long-enough-1"})
            assert r.status_code in (200, 303), r.status_code
            r = c.get(f"/webface/characters/{char_id}/rag/search",
                      params={"q": "salted lamprey kegs"})
            assert r.status_code == 200, (r.status_code, r.text)
            found = r.json()
            assert found["hits"] and found["hits"][0]["document_id"] == doc_two, found
            print(f"PASS after RESTART search still finds document two (status 200): "
                  f"paths={found['hits'][0]['paths']} - persistence from disk")
            r = c.get(f"/webface/characters/{char_id}/rag/documents")
            assert r.status_code == 200 and r.json()["total"] == 1, r.text
            print("PASS after RESTART document list holds exactly document two (status 200)")
        print("RAG-04 PROOF: ALL PASS")
        return 0
    finally:
        pair.stop()
        print("proof pair shut down (no processes left)")


if __name__ == "__main__":
    raise SystemExit(main())
