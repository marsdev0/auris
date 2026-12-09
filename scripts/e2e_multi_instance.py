"""
P13-D2 多实例调度 · 七个验收场景的演练脚本(实施步骤文档「做完长什么样」的验收场景 1–7)。

走前端同一条路提交(localhost:5173 → vite 代理 → gateway → user / ai);DB 只读;
会做的"写"操作:提交任务、调 ai 的内部接口(心跳 / 事件 / isolate / restore)、kill 进程、起停第二个 ai、重拉被杀的 engine。
每个场景一个函数,逐条期望打印 PASS / FAIL + 证据,最后一行小结;任一 FAIL 退出码为 1。

前提(都在仓库根目录):
  - infra 在跑;前端 / gateway / user / ai 按 .agents/skills/auris-dev 起好,日志在 tmp/run-*.log
  - 两个 engine:make run-engine(18000,日志 tmp/run-engine-a.log)
                PORT=18010 DUB_DIR=data/dubbing-b make run-engine(18010,日志 tmp/run-engine-b.log)
  - 没有在途任务(每个场景开始会等两台空槽 == 容量)
  - 素材走公网直链:tests/assets/{zh,en}.mp3 的 jsDelivr 链接(音频形态,16–50 s)+ BV1igxF6dEwf(5 min 视频)

用法:
  uv run python scripts/e2e_multi_instance.py s24   # 场景 2 + 4:压满再提交 / 旧 epoch 心跳与终态事件(约 3 min)
  uv run python scripts/e2e_multi_instance.py s15   # 场景 1 + 5:20 个短任务分摊 / 两个 ai 同跑只派一次(约 5 min;会起一个 ai 在 8084)
  uv run python scripts/e2e_multi_instance.py s6    # 场景 6:隔离 A(约 3 min)
  uv run python scripts/e2e_multi_instance.py s3    # 场景 3:synth 中途 kill -9 持有者(约 8 min;会杀并重拉一个 engine)
  uv run python scripts/e2e_multi_instance.py s7    # 场景 7:终态回调丢失(约 4 min;会停 / 重启 ai)
  uv run python scripts/e2e_multi_instance.py all   # 按上面顺序全跑,约 25 min
  uv run python scripts/e2e_multi_instance.py list  # 只列场景
账号:环境变量 E2E_USER / E2E_PASS,没设就读 .env 的 AURIS_TEST_USER / AURIS_TEST_PASSWORD。

注意:
  - 本机若开了系统代理(且例外里没有 localhost),自己用 curl / httpx 探测服务时要关掉代理(httpx 传 trust_env=False,
    curl 加 --noproxy '*');engine 发往控制面的客户端已经是 trust_env=False。
  - vite 只绑 [::1]:浏览器和探测都用 http://localhost:5173,不要用 127.0.0.1。
  - 场景 7 验的是"终态回调丢失后靠租约过期重派补发终态":重派常落回原实例(两台空槽数相同的平局按主键顺序),
    tasks.accept 对注册表里已终态的任务会补发终态、不重跑——2026-12-09 就是这个场景抓出该缺陷的。
"""

import collections
import json
import os
import subprocess
import sys
import time

import httpx

BASE, AI = "http://localhost:5173", "http://127.0.0.1:8081"
ASSET = "https://cdn.jsdelivr.net/gh/marsdev0/auris@main/tests/assets"
ZH, EN = f"{ASSET}/zh.mp3", f"{ASSET}/en.mp3"          # 45 s 中文直通 ≈ 16 s 跑完;85 s 英文要翻译,长一些
BV = "https://www.bilibili.com/video/BV1igxF6dEwf"      # 5 min 视频
LOG = {"18000": os.getenv("E2E_LOG_A", "tmp/run-engine-a.log"), "18010": os.getenv("E2E_LOG_B", "tmp/run-engine-b.log")}
AI_LOGS = [os.getenv("E2E_LOG_AI", "tmp/run-ai.log"), "tmp/run-ai-2.log"]
TAG = int(time.time())
RESULTS = []


def q(sql):
    out = subprocess.run(["docker", "exec", "auris-mysql", "mysql", "-uroot", "-proot", "auris", "-N", "-e", sql],
                         capture_output=True, text=True).stdout
    return [l.split("\t") for l in out.strip().splitlines()]


COLS = ("id status engine_instance_id lease_epoch attempt lease_expires_at step_index step_total progress error_msg callback_token kind").split()


def row(tid):
    r = q(f"SELECT {','.join(COLS)} FROM dubbing_task WHERE id={tid}")
    return dict(zip(COLS, r[0])) if r else None


def instances():
    return {r[0]: dict(zip(("capacity", "slots_free", "status", "heartbeat_at"), r[1:])) for r in q(
        "SELECT id,capacity,slots_free,status,heartbeat_at FROM engine_instance")}


def in_flight():
    return int(q("SELECT COUNT(*) FROM dubbing_task WHERE status IN (0,1)")[0][0])


def port_of(inst_id):
    return inst_id.split(":")[1]


def _cred():
    """账号:命令行环境变量优先,否则读 .env(engine 的配置文件,python-dotenv 同源)。"""
    from dotenv import dotenv_values
    env = {k: v for k, v in dotenv_values(".env").items() if v}
    return (os.environ.get("E2E_USER") or env.get("AURIS_TEST_USER"),
            os.environ.get("E2E_PASS") or env.get("AURIS_TEST_PASSWORD"))


E2E_USER, E2E_PASS = _cred()


def client():
    return httpx.Client(base_url=BASE, timeout=60, trust_env=False)   # 本机系统代理会劫持 localhost


def submit(url):
    c = client()
    tok = c.post("/v1/auth/login", json={"username": E2E_USER, "password": E2E_PASS}).json()["data"]["accessToken"]
    r = c.post("/v1/dubbing", headers={"Authorization": f"Bearer {tok}"}, json={"url": url}).json()
    assert r.get("code") == 200000, r
    return str(r["data"]["recordId"])


def unit_done_on_s3(tid):
    out = subprocess.run(["uv", "run", "python", "-c",
                          f"from engine.dubbing import manifest; rs=list(manifest.store().list_records('{tid}')); "
                          "print(sum(1 for r in rs if r['kind']=='unit-done'))"], capture_output=True, text=True).stdout.strip()
    return int(out.splitlines()[-1]) if out else -1


def unit_texts(tid):
    """S3 上 resplit 一步的 units.json(被杀那一代写的,续跑的那代会原样复用)里每个单元的文本。"""
    code = f"""
import asyncio, json, pathlib, tempfile
from engine.dubbing import manifest
async def main():
    p = await manifest.load_task_progress("{tid}")
    dst = pathlib.Path(tempfile.mkdtemp()) / "units.json"
    await manifest.fetch_output("{tid}", p, "resplit", "units.json", dst)
    print(json.dumps([(s["text"] if isinstance(s, dict) else s.text) for s in manifest.read_segs(dst)], ensure_ascii=False))
asyncio.run(main())
"""
    out = subprocess.run(["uv", "run", "python", "-c", code], capture_output=True, text=True)
    try:
        return json.loads(out.stdout.strip().splitlines()[-1])
    except Exception:
        return None


def alive(port):
    """Java 服务活着 = 对 POST /v1/dubbing 回 400 / 401(正常拒绝);没监听 / 连接拒绝 = False。"""
    try:
        return httpx.post(f"http://127.0.0.1:{port}/v1/dubbing", timeout=3, trust_env=False).status_code in (400, 401)
    except Exception:
        return False


def engine_up(port):
    try:
        return httpx.get(f"http://127.0.0.1:{port}/health", timeout=2, trust_env=False).status_code == 200
    except Exception:
        return False


def wait(pred, timeout, step=2.0, what=""):
    """轮询到 pred() 为真,返回它的值;超时返回 None。"""
    t0 = time.time()
    while time.time() - t0 < timeout:
        v = pred()
        if v:
            return v
        time.sleep(step)
    return None


def since(path, offset):
    """日志从 offset 字节之后的内容。"""
    try:
        with open(path, "rb") as f:
            f.seek(offset)
            return f.read().decode("utf-8", "replace")
    except FileNotFoundError:
        return ""


def sizes():
    return {p: os.path.getsize(p) if os.path.exists(p) else 0 for p in list(LOG.values()) + AI_LOGS}


def engine_text(offs, port):
    return since(LOG[port], offs[LOG[port]])


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond)))
    print(f"{'PASS' if cond else 'FAIL'}  {name}" + (f"  —  {detail}" if detail else ""), flush=True)


def section(title):
    print(f"\n======== {title}  ========@", flush=True)


def idle(timeout=60):
    """等两台都空槽 == 容量(上一轮的任务清干净)——不然分布断言会被上一轮的占用带偏。"""
    return wait(lambda: in_flight() == 0 and all(i["slots_free"] == i["capacity"] for i in instances().values())
                and all(i["status"] == "NORMAL" for i in instances().values()), timeout, 3)


# ---------------------------------------------------------------- 场景 2 + 4
def s24():
    section("场景 2:压满 A 再提交 → 落到 B;全忙则留 INIT,不失败 / 场景 4:旧 epoch 心跳 409、旧 epoch 终态事件被忽略")
    assert idle(), "两台没空出来,先等上一轮"
    offs = sizes()
    ids = [submit(f"{EN}?e2e=s24-{TAG}-{i}") for i in range(5)]
    print("submitted", [i[-4:] for i in ids], flush=True)
    wait(lambda: sum(1 for i in ids if row(i)["status"] == "1") >= 4, 40)
    rows = {i: row(i) for i in ids}
    running = {i: r for i, r in rows.items() if r["status"] == "1"}
    queued = [i for i, r in rows.items() if r["status"] == "0"]
    dist = collections.Counter(r["engine_instance_id"][-5:] for r in running.values())
    check("#2 四个在跑的任务两台都有、每台不超过容量 2(最空闲优先)",
          set(dist) == {"18000", "18010"} and max(dist.values()) <= 2, f"分布 {dict(dist)}")
    qr = row(queued[0]) if queued else None
    check("#2 第五个全忙时留在 INIT、不计 attempt",
          qr is not None and qr["attempt"] == "0" and qr["lease_epoch"] == "0", f"status={qr and qr['status']} attempt={qr and qr['attempt']}")

    # ---- 场景 4:挑一个在跑的任务,伪造旧派代次的心跳和终态事件
    tid, r = next(iter(running.items()))
    token, ep = r["callback_token"], int(r["lease_epoch"])

    def hb(epoch, tok=token):
        return httpx.post(f"{AI}/internal/dubbing/heartbeat", params={"token": tok}, trust_env=False, timeout=10,
                          json={"task_id": tid, "epoch": epoch, "step": "synth", "units_done": 0, "units_total": 0})

    def event(epoch, status, error):
        task = {"task_id": tid, "status": status, "step_index": 5, "step_total": 6, "kind": r["kind"], "title": "FORGED",
                "error": error, "epoch": epoch, "audio_bytes": 12345}
        return httpx.post(f"{AI}/internal/dubbing/event", params={"token": token}, json={"event": "done" if status == 2 else "failed", "task": task},
                          trust_env=False, timeout=10)

    r_new, r_wrong, r_ok = hb(ep + 5), hb(ep, tok="deadbeef"), hb(ep)
    check("#4 非现任 epoch 的心跳 → 409", r_new.status_code == 409, f"epoch {ep + 5} vs 现任 {ep}: HTTP {r_new.status_code}")
    check("#4 错 token 的心跳 → 404(对照组)", r_wrong.status_code == 404, f"HTTP {r_wrong.status_code}")
    check("#4 现任 epoch 的心跳 → 200(对照组)", r_ok.status_code == 200, f"HTTP {r_ok.status_code}")
    before = row(tid)
    e1, e2 = event(ep + 5, 3, "forged failure"), event(ep + 5, 2, None)
    time.sleep(1)
    after = row(tid)
    same = all(after[k] == before[k] for k in ("status", "error_msg", "step_index", "attempt", "lease_epoch"))
    check("#4 非现任 epoch 的终态事件(failed / done)接口收下但 DB 一字不变",
          e1.status_code == 200 and e2.status_code == 200 and same and after["status"] == "1",
          f"HTTP {e1.status_code}/{e2.status_code};status={after['status']} error={after['error_msg']!r}")
    ai = since("tmp/run-ai.log", offs["tmp/run-ai.log"])
    ign = ai.count("stale epoch event ignored")
    rej = ai.count("heartbeat rejected (stale epoch)")
    check("#4 ai 日志留下了丢弃记录", ign >= 2 and rej >= 1, f"stale epoch event ignored ×{ign},heartbeat rejected ×{rej}")

    # ---- 场景 2 后半:有空槽后第五个被派出去,五个都跑完
    got = wait(lambda: (x := row(queued[0])) and x["status"] == "1" and x, 150) if queued else None
    check("#2 有空槽后第五个被派出去(没失败)", got is not None and got["attempt"] == "1",
          f"{got and 'inst=' + got['engine_instance_id'][-5:]} attempt={got and got['attempt']}" if got else "超时")
    wait(lambda: all(row(i)["status"] in ("2", "3") for i in ids), 300)
    st = collections.Counter(row(i)["status"] for i in ids)
    check("#2 五个任务最终都 COMPLETED", st == {"2": 5}, dict(st))


# ---------------------------------------------------------------- 场景 1 + 5
def s15():
    section("场景 1:两实例提交 20 个短任务,两台都拿到 / 场景 5:两个 ai 同时跑调度循环,同一任务只被派一次")
    assert idle(), "两台没空出来,先等上一轮"
    subprocess.Popen(["bash", "-c", "SERVER_PORT=8084 nohup make run-ai > tmp/run-ai-2.log 2>&1 &"])
    up = wait(lambda: alive(8084), 240, 3)
    check("#5 第二个 ai(8084)起来了,和 8081 共用同一套 DB", bool(up), "POST /v1/dubbing → 401" if up else "240 s 内没起来")
    try:
        offs = sizes()
        ids = [submit(f"{ZH}?e2e=s15-{TAG}-{i}") for i in range(20)]
        t0 = time.time()
        print("submitted 20:", [i[-4:] for i in ids], flush=True)
        wait(lambda: all(row(i)["status"] != "0" for i in ids), 600)
        t_disp = time.time() - t0
        wait(lambda: all(row(i)["status"] in ("2", "3") for i in ids), 600)
        t_all = time.time() - t0
        rows = {i: row(i) for i in ids}
        dist = collections.Counter(r["engine_instance_id"][-5:] for r in rows.values())
        check("#1 20 个任务两台都拿到,无一台为 0", set(dist) == {"18000", "18010"} and all(v > 0 for v in dist.values()), f"分布 {dict(dist)}")
        st = collections.Counter(r["status"] for r in rows.values())
        check("#1 20 个全部跑完(提交不因引擎忙失败)", st == {"2": 20}, f"{dict(st)};全部派完 {t_disp:.0f} s,全部跑完 {t_all:.0f} s")
        # epoch 可以 >1:两个 ai 同时抢同一个空槽,输的一方 decSlots 失败把行放回 INIT(只涨 epoch 不涨 attempt),下一轮再领。
        # "只被派一次"看 attempt(=1)和 engine 侧 accept 次数(=1),不看 epoch。
        check("#5 每个任务 attempt=1(真派出去只有一次);epoch 因抢槽放回可以 >1",
              all(r["attempt"] == "1" for r in rows.values()),
              f"attempt 集合 {sorted({r['attempt'] for r in rows.values()})};epoch 分布 {dict(collections.Counter(r['lease_epoch'] for r in rows.values()))}")
        acc = {i: sum(engine_text(offs, p).count(f"task {i} accepted") for p in LOG) for i in ids}
        check("#5 engine 侧每个任务只被 accept 一次", set(acc.values()) == {1}, f"accept 次数分布 {dict(collections.Counter(acc.values()))}")
        c0 = {p: since(p, offs[p]).count("claim: 0 rows") for p in AI_LOGS}
        sample = next((l for p in AI_LOGS for l in since(p, offs[p]).splitlines() if "claim: 0 rows" in l), "")
        n0 = sum(c0.values())
        if n0 >= 1:
            check("#5 两个 ai 抢同一行时输的一方记 'claim: 0 rows'(行级 CAS 生效)", True,
                  f"8081 ×{c0[AI_LOGS[0]]}, 8084 ×{c0[AI_LOGS[1]]};例:{sample[sample.find('claim'):][:80]}")
        else:                                                   # 时序相关:两个 ai 的 2 s 周期没在同一瞬间撞上就看不到,不算失败
            print("INFO  #5 本轮没观察到 'claim: 0 rows'(两个 ai 的调度周期没撞上,时序相关);只派一次已由 attempt / accept 证明", flush=True)
    finally:
        pid = subprocess.run("lsof -nP -iTCP:8084 -sTCP:LISTEN -t", shell=True, capture_output=True, text=True).stdout.split()
        if pid:
            subprocess.run(f"kill {' '.join(pid)}", shell=True)
        gone = wait(lambda: not subprocess.run("lsof -nP -iTCP:8084 -sTCP:LISTEN -t", shell=True, capture_output=True, text=True).stdout.strip(), 30)
        print("第二个 ai 已停" if gone else "第二个 ai 没停干净,手动检查 8084", flush=True)


# ---------------------------------------------------------------- 场景 6
def s6():
    section("场景 6:隔离 A → 新单全落 B;A 在途任务跑完")
    assert idle(), "两台没空出来,先等上一轮"
    ida = submit(f"{EN}?e2e=s6-{TAG}-a")
    wait(lambda: (x := row(ida)) and x["status"] == "1" and x, 60)
    a = row(ida)["engine_instance_id"]
    b = next(i for i in instances() if i != a)
    print(f"A = {a}(持有在途任务), B = {b}", flush=True)
    r = httpx.post(f"{AI}/internal/dubbing/instance/{a}/isolate", trust_env=False, timeout=10)
    check("#6 isolate 接口 200,DB 里 A = ISOLATED", r.status_code == 200 and instances()[a]["status"] == "ISOLATED", f"HTTP {r.status_code}, status={instances()[a]['status']}")
    idb = [submit(f"{EN}?e2e=s6-{TAG}-b{i}") for i in (1, 2)]
    ok = wait(lambda: all((x := row(i)) and x["status"] == "1" for i in idb) and [row(i)["engine_instance_id"] for i in idb], 60)
    check("#6 隔离后提交的两个都落到 B", bool(ok) and set(ok) == {b}, f"{[i[-5:] for i in ok] if ok else '超时'}")
    wait(lambda: row(ida)["status"] in ("2", "3"), 240)
    ra = row(ida)
    check("#6 A 的在途任务照常跑完(COMPLETED)", ra["status"] == "2", f"status={ra['status']} inst={ra['engine_instance_id'][-5:]}")
    still = instances()[a]["status"]
    check("#6 隔离期间 A 的实例心跳没有把状态改回去(>30 s 后仍是 ISOLATED)", still == "ISOLATED", f"status={still}")
    r = httpx.post(f"{AI}/internal/dubbing/instance/{a}/restore", trust_env=False, timeout=10)
    check("#6 restore 接口 200,DB 里 A = NORMAL", r.status_code == 200 and instances()[a]["status"] == "NORMAL", f"HTTP {r.status_code}, status={instances()[a]['status']}")
    idc = submit(f"{EN}?e2e=s6-{TAG}-c")
    got = wait(lambda: (x := row(idc)) and x["status"] == "1" and x, 90)
    check("#6 恢复后新单又能派给 A 或 B(任意一台,不再只限 B)", got is not None, f"inst={got and got['engine_instance_id'][-5:]}" if got else "超时")
    wait(lambda: all(row(i)["status"] in ("2", "3") for i in idb + [idc]), 300)
    st = collections.Counter(row(i)["status"] for i in idb + [idc])
    check("#6 B 上的三个都 COMPLETED", st == {"2": 3}, dict(st))


# ---------------------------------------------------------------- 场景 3
def s3():
    section("场景 3:synth 中途 kill -9 持有者 → ≤130 s 内换台续跑 → COMPLETED;dub.srt 与被杀那代一致")
    assert idle(), "两台没空出来,先等上一轮"
    tid = submit(f"{BV}?e2e=s3-{TAG}")
    got = wait(lambda: (x := row(tid)) and x["status"] == "1" and x, 60)
    victim, survivor = got["engine_instance_id"], None
    survivor = next(i for i in instances() if i != victim)
    print(f"task …{tid[-4:]} 派给 {victim};等它进 synth 并做出 ≥20 个单元", flush=True)

    def in_synth():
        x = row(tid)
        try:
            p = json.loads(x["progress"] or "{}")
        except Exception:
            return None
        return x if x["step_index"] == "5" and p.get("units_done", 0) >= 20 else None

    wait(in_synth, 600, 5)
    n_before = unit_done_on_s3(tid)
    units_before = unit_texts(tid)
    pid = subprocess.run(f"lsof -nP -iTCP:{port_of(victim)} -sTCP:LISTEN -t", shell=True, capture_output=True, text=True).stdout.split()
    t_kill = time.time()
    subprocess.run(f"kill -9 {' '.join(pid)}", shell=True)
    print(f"kill -9 {victim} (pid {pid}) at T+0,S3 上已有 {n_before} 条 unit-done", flush=True)
    moved = wait(lambda: (x := row(tid)) and x["engine_instance_id"] == survivor and x, 200, 2)
    dt = time.time() - t_kill
    check("#3 ≤130 s 内 DB 归属换成另一台、attempt=2", moved is not None and dt <= 130 and moved["attempt"] == "2",
          f"{dt:.0f} s 后 inst={moved and moved['engine_instance_id'][-5:]} attempt={moved and moved['attempt']} epoch={moved and moved['lease_epoch']}")
    time.sleep(20)                                                    # 让 B 把归约 / 续跑的日志写出来
    txt = since(LOG[port_of(survivor)], 0)
    m = next((l for l in txt.splitlines() if tid in l and "resume synth from unit" in l), "")
    check("#3 另一台日志 'resume synth from unit N',N == 被杀前 S3 上的单元数", bool(m) and f"from unit {n_before}," in m, m[m.find("resume"):][:70] or "没找到")
    wait(lambda: row(tid)["status"] in ("2", "3"), 600, 5)
    fin = row(tid)
    check("#3 最终 COMPLETED", fin["status"] == "2", f"status={fin['status']} error={fin['error_msg']}")
    # dub.srt vs 被杀那一代的翻译 / 重切产物 units.json:B 复用它,字幕条数与文本必须一致
    # (完成时中间产物会被清掉,所以 units 的文本在被杀那一刻就读出来)
    try:
        c = client()
        tok = c.post("/v1/auth/login", json={"username": E2E_USER, "password": E2E_PASS}).json()["data"]["accessToken"]
        srt_url = c.get(f"/v1/dubbing/{tid}/asset-url", headers={"Authorization": f"Bearer {tok}"}, params={"kind": "srt"}).json()["data"]["url"]
        srt = httpx.get(srt_url, trust_env=False, timeout=30).text
        texts = [blk.strip().splitlines()[-1].strip() for blk in srt.strip().split("\n\n") if blk.strip()]
    except Exception as e:
        texts = None
        print("读 dub.srt 失败:", repr(e), flush=True)
    n = n_before
    same_n = texts is not None and units_before is not None and len(texts) == len(units_before)
    same_head = same_n and units_before[:n] == texts[:n]
    check("#3 dub.srt 与被杀那代产物一致(条数 + 前 N 条文本)", same_n and same_head,
          f"字幕 {len(texts or [])} 条 / units {len(units_before or [])} 个;前 {n} 条文本{'一致' if same_head else '不一致'}")
    subprocess.Popen(["bash", "-c", f"PORT={port_of(victim)} " + ("DUB_DIR=data/dubbing-b " if victim.endswith("18010") else "") + "nohup make run-engine > " + LOG[port_of(victim)] + " 2>&1 &"])
    back = wait(lambda: engine_up(port_of(victim)), 60)
    print(f"被杀的 {victim} 已重新拉起:{'ok' if back else '失败'}", flush=True)


# ---------------------------------------------------------------- 场景 7
def s7(force_same=False):
    section("场景 7:终态回调丢失 4 次 → 租约过期 → 重派 → 只补发终态,不重跑" + ("(强制重派落回原实例)" if force_same else ""))
    assert idle(), "两台没空出来,先等上一轮"
    tid = submit(f"{EN}?e2e=s7{'b' if force_same else ''}-{TAG}")
    got = wait(lambda: (x := row(tid)) and x["status"] == "1" and x, 60)
    holder = got["engine_instance_id"]
    other = next(i for i in instances() if i != holder)
    if force_same:                                                    # 把另一台隔离掉,重派只能落回原实例
        httpx.post(f"{AI}/internal/dubbing/instance/{other}/isolate", trust_env=False, timeout=10)
    offs = sizes()
    wait(lambda: int(row(tid)["step_index"]) >= 3, 300, 1)           # 进 synth 再动手:终态回调马上就要来了
    pid = subprocess.run("lsof -nP -iTCP:8081 -sTCP:LISTEN -t", shell=True, capture_output=True, text=True).stdout.split()
    subprocess.run(f"kill {' '.join(pid)}", shell=True)              # 停 ai:回调 / 心跳都发不出去
    t_kill = time.time()
    print(f"ai 已停(pid {pid}),持有者 {holder}", flush=True)
    lost = wait(lambda: tid in engine_text(offs, port_of(holder)) and "attempt 4/4 failed" in engine_text(offs, port_of(holder)), 120, 3)
    check("#7 engine 侧终态回调 4 次全失败后放弃(日志 attempt 4/4 failed)", bool(lost), f"{time.time() - t_kill:.0f} s 后看到" if lost else "120 s 内没看到")
    time.sleep(20)
    n_done = unit_done_on_s3(tid)                                      # 第一代已经跑完:此刻的单元数就是基线
    subprocess.Popen(["bash", "-c", "nohup make run-ai > tmp/run-ai.log 2>&1 &"])
    wait(lambda: alive(8081), 240, 3)
    t_up = time.time()
    print(f"ai 重新起来({t_up - t_kill:.0f} s after kill)", flush=True)
    fin = wait(lambda: (x := row(tid)) and x["status"] in ("2", "3") and x, 420, 3)
    dt = time.time() - t_kill
    if force_same:
        httpx.post(f"{AI}/internal/dubbing/instance/{other}/restore", trust_env=False, timeout=10)
    check("#7 重派后最终 COMPLETED", fin is not None and fin["status"] == "2",
          f"{dt:.0f} s 后 status={fin and fin['status']} epoch={fin and fin['lease_epoch']} attempt={fin and fin['attempt']} inst={fin and fin['engine_instance_id'][-5:]} error={fin and fin['error_msg']}")
    check("#7 走的是重派:epoch=2、attempt=2", fin is not None and fin["lease_epoch"] == "2" and fin["attempt"] == "2")
    if fin is not None:
        # 分界 = 持有者日志里最后一条 "gave up after 4 attempts";之后与该任务有关的日志里不该有任何管线动作
        # (重派落回原实例时 accept 不打 accepted 日志,落去另一台时会有 accepted + 很快完成——两种都不该有 download / synth)
        lines = engine_text(offs, port_of(holder)).splitlines()
        cut = max([k for k, l in enumerate(lines) if tid in l and "gave up" in l] or [-1])
        tail = [l for l in lines[cut + 1:] if tid in l and "GET /" not in l and "HEAD /" not in l]
        rework = [l for l in tail if any(w in l for w in ("download", "synth", "transcribe", "translate", "chunk"))]
        check("#7 只补发终态,不重跑(回调放弃之后该任务没有任何 download / synth / transcribe 日志)", cut >= 0 and not rework,
              f"放弃回调之后该任务日志 {len(tail)} 行" + (f";有重跑嫌疑:{rework[0][:90]}" if rework else ""))
    n_after = unit_done_on_s3(tid)
    check("#7 S3 上的 unit-done 记录数不变(没有重做任何单元)", n_after == n_done, f"第一代跑完时 {n_done} 条 → 最终 {n_after} 条")


SCENARIOS = {                                        # 顺序 = 建议的演练顺序:由轻到重,重的会杀进程
    "s24": ("场景 2 + 4", s24),
    "s15": ("场景 1 + 5", s15),
    "s6": ("场景 6", s6),
    "s3": ("场景 3", s3),
    "s7": ("场景 7", s7),
}


def run_all():
    for name, (title, fn) in SCENARIOS.items():
        try:
            fn()
        except Exception as e:                       # 单个场景炸了不影响后面的;小结里记为 FAIL
            print(f"FAIL  {title} 场景脚本异常:{e!r}", flush=True)
            RESULTS.append((f"{title}:脚本跑完", False))
        time.sleep(5)


if __name__ == "__main__":
    if sys.argv[1:] == ["list"]:
        for name, (title, _) in SCENARIOS.items():
            print(f"{name:5s} {title}")
        sys.exit(0)
    todo = list(SCENARIOS) if sys.argv[1:] == ["all"] else [sys.argv[1]]
    for name in todo:
        SCENARIOS[name][1]()
    print("\n==== 小结 ====")
    for name, ok in RESULTS:
        print(("PASS  " if ok else "FAIL  ") + name)
    sys.exit(0 if all(ok for _, ok in RESULTS) else 1)
