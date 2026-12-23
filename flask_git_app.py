#==================================================================================
# [실습] 3단 Git Agent 웹 서비스 (Flask)
#   - agent_git.ipynb 코드를 웹으로 옮긴 버전
#   - 실행 : python flask_git_app.py  →  http://127.0.0.1:9991
#
#   3단 구조
#     [1단] workspace   : 일반 작업 폴더 (git 아님)
#     [2단] local_repo  : 로컬 Git 저장소           workspace --> local  = add + commit
#     [3단] remote_repo : 원격 저장소(Bare/GitHub)  local     --> remote = push
#                                                   remote    --> local  = pull
#
#   화면(templates)
#     index.html        : 공통 레이아웃(헤더/네비/모달) - 페이지 이동은 ajax 로 본문만 교체
#     _board.html       : 3단 보드 (파일 드래그 앤 드롭 = git 명령)
#     _history.html     : 버전 이력 / 커밋 내용 / 예전 버전 꺼내기
#     _branch.html      : 브랜치 / 머지 / 흐름 그래프
#     _conflict.html    : 충돌 해결 (ours / theirs 좌우 비교 + AI 합치기)
#     _agent.html       : AI 에이전트 채팅 + git 실행 로그
#==================================================================================
import os, re, json, shutil, subprocess, threading, urllib.request, urllib.error, urllib.parse
from pathlib import Path
from datetime import datetime

from flask import Flask, render_template, request, jsonify, abort

# ---------------- claude ------------------
import anthropic
from dotenv import load_dotenv, find_dotenv, dotenv_values

import warnings
warnings.filterwarnings('ignore')

#-------------------- API 인증 -----------
BASE = Path(__file__).resolve().parent
OS_ENV_KEYS = set(os.environ)  # .env 를 읽기 전부터 있던 환경변수 (.env 에서 온 값과 구분)
load_dotenv(find_dotenv())
load_dotenv(BASE / ".env")    # ANTHROPIC_API_KEY, GITHUB_TOKEN

client = anthropic.Anthropic()

MODEL        = "claude-opus-5-5"      # 기본 (메인 에이전트)
MODEL_WORKER = "claude-sonnet-5-5"    # 작업자/서브에이전트
MODEL_FAST   = "claude-haiku-5-5"     # 분류·라우팅 등 단순작업

ENV_FILE = Path(os.getenv("GIT_AGENT_ENV", BASE / ".env"))     # 각자 PC 의 .env : GITHUB_TOKEN / GIT_USER_NAME / GIT_USER_EMAIL
MY_TOKEN = os.getenv("GITHUB_TOKEN", "")    # 화면/로그 출력 시 *** 로 가림

#-------------------- 3단 경로 (agent_git.ipynb 와 같은 위치) -----------
AGENT_DIR  = Path(os.getenv("GIT_AGENT_DIR", BASE / "git_agent_dir"))
WS_DIR     = AGENT_DIR / "workspace"          # 1단 : 일반 작업 폴더 (git 아님)
LOCAL_DIR  = AGENT_DIR / "local_repo"         # 2단 : 로컬 Git 저장소
REMOTE_DIR = AGENT_DIR / "remote_repo.git"    # 3단 : 원격 저장소 (테스트용 Bare)
MATE_DIR   = AGENT_DIR / "teammate_repo"      # 충돌 실습용 : 팀원의 로컬 저장소

DATA_DIR   = BASE / "data_git"                # 웹 서비스 전용 저장소 (실행 로그)
DATA_DIR.mkdir(parents=True, exist_ok=True)
LOG_JSON   = DATA_DIR / "git_log.json"

#-------------------- 웹 설정 (⚙️ 설정 화면에서 저장) -----------
#   ws_dir / local_dir : 1단·2단 폴더 경로 (원격 주소는 local_repo 의 origin 에 저장)
#   커밋 작성자(user.name / email) 는 여기 저장하지 않음 → 각자 .env 또는 GitHub 토큰 계정에서 읽음 (MY_IDENTITY)
#   allow_mate_github  : 원격이 실제 GitHub 일 때도 '팀원 시뮬레이션' 허용 여부 (기본 : 막음)
#   GIT_AGENT_DIR 환경변수가 있으면(자동 테스트) 설정 파일을 읽지 않음
SETTINGS_JSON = Path(os.getenv("GIT_AGENT_SETTINGS", DATA_DIR / "settings.json"))
SETTINGS = {
      "ws_dir"           : str(WS_DIR)
    , "local_dir"        : str(LOCAL_DIR)
    , "allow_mate_github": False
}

TIERS        = ["workspace", "local", "remote"]
IGNORE_PARTS = {".git", ".ipynb_checkpoints", "__pycache__"}
MAX_VIEW     = 200_000                         # 화면에 보여줄 파일 최대 글자수

LOCK = threading.RLock()                       # git 작업은 한 번에 하나씩 (동시 실행 시 index.lock 충돌 방지)

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 20 * 1024 * 1024    # 업로드 최대 20MB
app.json.ensure_ascii = False


#==================================================================================
# 공통함수
#==================================================================================
#---------- Claude 응답에서 text 블록만 꺼내 하나의 문자열로 합침 ----------
def MY_TEXT(response):
    return "".join(b.text for b in response.content if b.type == "text")


#---------- JSON 파일 읽기 / 저장 (임시파일에 쓴 뒤 교체 → 저장 중 깨짐 방지) ----------
def MY_LOAD_JSON(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return default

def MY_SAVE_JSON(path, data):
    tmp = Path(str(path) + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    tmp.replace(path)


#---------- 설정 파일 적용 : 경로 바꾸기 ----------
def MY_APPLY_PATHS():
    global WS_DIR, LOCAL_DIR, AGENT_DIR, MATE_DIR
    WS_DIR    = Path(SETTINGS["ws_dir"])
    LOCAL_DIR = Path(SETTINGS["local_dir"])
    try:                                                        # 두 폴더의 공통 상위 폴더 (비교 화면 경로 표시 / 팀원 저장소 위치)
        AGENT_DIR = Path(os.path.commonpath([WS_DIR.resolve(), LOCAL_DIR.resolve()]))
    except ValueError:                                          # 드라이브가 다르면 local_repo 의 상위 폴더
        AGENT_DIR = LOCAL_DIR.resolve().parent
    MATE_DIR  = AGENT_DIR / "teammate_repo"

if not os.getenv("GIT_AGENT_DIR"):
    SETTINGS.update(MY_LOAD_JSON(SETTINGS_JSON, {}))
    for k in ("user_name", "user_email"):                      # 예전 버전 설정 파일 : 작성자는 이제 .env 에서
        SETTINGS.pop(k, None)
    MY_APPLY_PATHS()


#---------- 현재 시각 / 툴 결과용 JSON 문자열 ----------
def MY_NOW():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")

def MY_JSON(obj):
    return json.dumps(obj, ensure_ascii=False, default=str)


#---------- 토큰 가리기 (원격 URL 에 토큰이 있어도 화면에는 ***) ----------
def MY_MASK(text):
    if MY_TOKEN:
        text = text.replace(MY_TOKEN, "***")
    return text


#---------- git 명령 실행 + 실행 로그 기록 ----------
#   -c core.quotepath=false : 한글 파일명 깨짐 방지
#   GIT_EDITOR=true         : 머지 메시지 편집기 창 대기 방지
#   GIT_TERMINAL_PROMPT=0   : GitHub 로그인 입력 대기 방지
#   LC_ALL=C.UTF-8          : 메시지 영어 고정 (rejected / CONFLICT 문자열로 판별)
#   GCM_INTERACTIVE=never   : Git Credential Manager 로그인 창 대기 방지 (창이 뜨면 서버 전체가 멈춤)
#   GitHub 인증              : .env 의 GITHUB_TOKEN 을 비밀번호로 바로 전달 (credential manager 를 거치지 않음)
#                              환경변수로 설정 → 명령줄/로그에 토큰이 보이지 않음, github.com 에만 적용
GIT_TIMEOUT = 90                 # git 명령 1개 최대 실행 시간(초) : 네트워크/인증 문제로 멈춰도 서버는 계속 동작

GIT_ENV = {
      **os.environ
    , "GIT_EDITOR"          : "true"
    , "GIT_TERMINAL_PROMPT" : "0"
    , "GCM_INTERACTIVE"     : "never"
    , "LC_ALL"              : "C.UTF-8"
}
TOKEN_KEYS = ("MY_GIT_TOKEN", "GIT_CONFIG_COUNT", "GIT_CONFIG_KEY_0", "GIT_CONFIG_VALUE_0", "GIT_CONFIG_KEY_1", "GIT_CONFIG_VALUE_1")

def MY_SET_TOKEN_ENV():
    """GITHUB_TOKEN → git 인증 환경변수 (토큰이 바뀌면 다시 호출)"""
    for k in TOKEN_KEYS:
        GIT_ENV.pop(k, None)
    if MY_TOKEN:
        GIT_ENV.update({
              "MY_GIT_TOKEN"     : MY_TOKEN
            , "GIT_CONFIG_COUNT" : "2"
            , "GIT_CONFIG_KEY_0" : "credential.https://github.com.helper"
            , "GIT_CONFIG_VALUE_0": ""                                                 # 기존 helper(credential manager) 해제
            , "GIT_CONFIG_KEY_1" : "credential.https://github.com.helper"
            , "GIT_CONFIG_VALUE_1": '!f() { echo username=x-access-token; echo "password=$MY_GIT_TOKEN"; }; f'
        })
MY_SET_TOKEN_ENV()
GIT_LOG = MY_LOAD_JSON(LOG_JSON, [])

#---------- 시간 초과 시 git + git 이 띄운 하위 프로세스(sh, 자격증명 관리자 등)까지 종료 ----------
#   subprocess.run(timeout) 은 git 만 종료 → 하위 프로세스가 출력 파이프를 잡고 있으면 끝날 때까지 대기함
def MY_KILL_TREE(p):
    if os.name == "nt":
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(p.pid)], capture_output=True)
    else:
        p.kill()
    try:
        p.communicate(timeout=3)
    except subprocess.TimeoutExpired:                # 그래도 파이프가 안 닫히면 직접 닫고 포기
        for f in (p.stdout, p.stderr):
            try: f.close()
            except Exception: pass

def MY_GIT(args, cwd=None, verbose=True):
    cwd = Path(cwd or LOCAL_DIR)
    p = subprocess.Popen(
          ["git", "-c", "core.quotepath=false", "-C", str(cwd)] + args
        , stdin=subprocess.DEVNULL
        , stdout=subprocess.PIPE
        , stderr=subprocess.PIPE
        , text=True
        , encoding="utf-8"
        , errors="replace"
        , env=GIT_ENV
    )
    try:
        stdout, stderr = p.communicate(timeout=GIT_TIMEOUT)
        res = subprocess.CompletedProcess(args, p.returncode, stdout, stderr)
    except subprocess.TimeoutExpired:
        MY_KILL_TREE(p)
        res = subprocess.CompletedProcess(args, 124, "", f"시간 초과({GIT_TIMEOUT}초) : 네트워크 또는 GitHub 인증(GITHUB_TOKEN)을 확인하세요.")
    out = {
          "cmd" : MY_MASK("git " + " ".join(args))
        , "ok"  : res.returncode == 0
        , "out" : MY_MASK(res.stdout.rstrip())      # 앞쪽 공백 유지 (status --porcelain)
        , "err" : MY_MASK(res.stderr.strip())
    }
    if verbose:
        GIT_LOG.append({"time": MY_NOW(), "repo": cwd.name, "cmd": out["cmd"], "ok": out["ok"],
                        "msg": (out["err"] or out["out"])[:300]})
        del GIT_LOG[:-500]                           # 최근 500건만 보관
        MY_SAVE_JSON(LOG_JSON, GIT_LOG)
    return out


#---------- 경로 검사 (../ 로 폴더 밖 접근, .git 내부 접근 차단) ----------
def MY_SAFE_PATH(base, rel):
    base = Path(base).resolve()
    p    = (base / rel).resolve()
    if not rel or not p.is_relative_to(base) or p == base or ".git" in Path(rel).parts:
        raise ValueError(f"허용되지 않는 경로입니다: {rel}")
    return p


#---------- 두 파일 내용 비교 (CRLF/LF 차이 무시) ----------
def MY_SAME(a, b):
    return Path(a).read_bytes().replace(b"\r\n", b"\n") == Path(b).read_bytes().replace(b"\r\n", b"\n")


#---------- 현재 브랜치 / 병합 진행 여부 / 충돌 파일 ----------
def MY_BRANCH_NOW():
    return MY_GIT(["branch", "--show-current"], verbose=False)["out"].strip()

def MY_IS_MERGING():
    return (LOCAL_DIR / ".git" / "MERGE_HEAD").exists()

def MY_CONFLICT_FILES():
    res = MY_GIT(["diff", "--name-only", "--diff-filter=U"], verbose=False)
    return [f for f in res["out"].split("\n") if f]


#---------- 3단 폴더 준비 여부 (노트북 '3단 분할 저장소 세팅' 셀을 먼저 실행해야 함) ----------
def MY_READY():
    return (LOCAL_DIR / ".git").exists() and WS_DIR.exists()       # 원격은 Bare/GitHub 어느 쪽이든 origin 으로 연결


#==================================================================================
# [1] 3단 상태
#==================================================================================
#---------- 단계별 파일 목록 ----------
def MY_FILES(tier):
    if tier == "workspace" or tier == "local":
        base = WS_DIR if tier == "workspace" else LOCAL_DIR
        return sorted(
            p.relative_to(base).as_posix()
            for p in base.rglob("*")
            if p.is_file() and not (IGNORE_PARTS & set(p.relative_to(base).parts))
        )
    elif tier == "remote":
        #------ 실제 연결된 원격(origin : Bare 또는 GitHub)을 fetch 한 결과(origin/브랜치) 기준
        res = MY_GIT(["ls-tree", "-r", "--name-only", f"origin/{MY_BRANCH_NOW()}"], verbose=False)
        return [f for f in res["out"].split("\n") if f] if res["ok"] else []
    raise ValueError(f"tier 는 {TIERS} 중 하나: {tier}")


#---------- 단계별 폴더 목록 (탐색기 트리용) ----------
#   workspace / local : 실제 폴더 (빈 폴더 포함 - git 은 빈 폴더를 저장하지 않음)
#   remote            : 파일 경로에서 폴더 추출
def MY_DIRS(tier, files=None):
    if tier == "workspace" or tier == "local":
        base = WS_DIR if tier == "workspace" else LOCAL_DIR
        return sorted(
            p.relative_to(base).as_posix()
            for p in base.rglob("*")
            if p.is_dir() and not (IGNORE_PARTS & set(p.relative_to(base).parts))
        )
    dirs = set()
    for f in (files if files is not None else MY_FILES("remote")):
        parts = f.split("/")[:-1]
        for i in range(1, len(parts) + 1):
            dirs.add("/".join(parts[:i]))
    return sorted(dirs)


#---------- 원격과의 차이 (ahead : push 필요 / behind : pull 필요) ----------
def MY_SYNC_INFO(fetch=True):
    branch = MY_BRANCH_NOW()
    if fetch:
        MY_GIT(["fetch", "origin"], verbose=False)
    res = MY_GIT(["rev-list", "--left-right", "--count", f"{branch}...origin/{branch}"], verbose=False)
    if not res["ok"]:
        return {"branch": branch, "ahead": None, "behind": None, "msg": "원격에 아직 없는 브랜치 (push 하면 생성)"}
    ahead, behind = map(int, res["out"].split())
    return {"branch": branch, "ahead": ahead, "behind": behind}


#---------- local_repo 의 커밋 안 된 파일 상태 ----------
def MY_STATUS_MAP():
    res = MY_GIT(["status", "--porcelain", "-uall"], verbose=False)
    st  = {}
    for line in res["out"].splitlines():
        code, name = line[:2], line[3:]
        if   code == "??"                        : st[name] = "new"
        elif "U" in code or code in ("AA", "DD") : st[name] = "conflict"
        else                                     : st[name] = "modified"
    return st


#---------- 파일별 마지막 버전 (GitHub 파일 목록처럼 : 이 파일을 마지막으로 바꾼 커밋) ----------
#   git log <ref> --name-only : 최신 커밋부터 내려가며 파일이 처음 나온 커밋 = 마지막 버전
#   결과는 커밋 해시별로 캐시 (새 커밋이 없으면 다시 계산하지 않음)
VER_CACHE = {}
VER_MAX   = 3000                                   # 너무 긴 이력은 최근 3000개 커밋까지만 확인

def MY_FILE_VERSIONS(ref):
    head = MY_GIT(["rev-parse", "--verify", "--quiet", ref], verbose=False)["out"].strip()
    if not head:
        return {}
    if head in VER_CACHE:
        return VER_CACHE[head]
    res = MY_GIT(["log", head, f"--max-count={VER_MAX}", "--name-only", "--format=%x1e%h%x1f%at%x1f%an%x1f%s"], verbose=False)
    ver = {}
    for block in res["out"].split("\x1e"):
        lines = block.strip("\n").split("\n")
        meta  = lines[0].split("\x1f")
        if len(meta) < 4:
            continue
        info = {"h": meta[0], "t": int(meta[1]), "a": meta[2], "s": meta[3][:120]}
        for f in lines[1:]:
            if f and f not in ver:
                ver[f] = info
    if len(VER_CACHE) > 20:
        VER_CACHE.clear()
    VER_CACHE[head] = ver
    return ver


#---------- 올릴 / 받을 변경이 있는 파일 (커밋 기준) ----------
#   올릴 : git diff --name-only origin/<브랜치>...HEAD   (내 커밋에서 바뀐 파일 = push 전)
#   받을 : git diff --name-only HEAD...origin/<브랜치>   (원격 커밋에서 바뀐 파일 = pull 필요)
def MY_SYNC_FILES(sync):
    if not sync.get("ahead") and not sync.get("behind"):
        return set(), set()
    b = sync["branch"]
    names = lambda rng: set(f for f in MY_GIT(["diff", "--name-only", rng], verbose=False)["out"].split("\n") if f)
    return (names(f"origin/{b}...HEAD") if sync.get("ahead") else set()), (names(f"HEAD...origin/{b}") if sync.get("behind") else set())


#---------- 3단 현황 (보드 화면 데이터) ----------
#   lv / rv : local(HEAD) / remote(origin/브랜치) 에서 이 파일의 마지막 버전 {h 해시, t 시각, a 작성자, s 메시지}
#   mt      : workspace 파일의 마지막 수정 시각 (git 아님)
#   up / down : 올릴(push 전) / 받을(pull 필요) 변경이 있는 파일
#   ign       : local_repo 에 있지만 .gitignore 로 제외되어 버전에 안 들어가는 파일
def MY_SHOW_3TIER(sync=None):
    ws, local, remote = MY_FILES("workspace"), MY_FILES("local"), MY_FILES("remote")
    st   = MY_STATUS_MAP()
    lv   = MY_FILE_VERSIONS("HEAD")
    rv   = MY_FILE_VERSIONS(f"origin/{MY_BRANCH_NOW()}")
    up, down = MY_SYNC_FILES(sync) if sync else (set(), set())
    ign  = set(MY_GIT(["ls-files", "--others", "--ignored", "--exclude-standard"], verbose=False)["out"].splitlines())   # .gitignore 로 제외된 local 파일
    rows = []
    for f in sorted(set(ws) | set(local) | set(remote)):
        in_ws = f in ws
        rows.append({
              "file"      : f
            , "workspace" : in_ws
            , "local"     : f in local
            , "remote"    : f in remote
            , "status"    : st.get(f, "")                                  # new / modified / conflict
            , "ws_diff"   : in_ws and f in local and not MY_SAME(WS_DIR / f, LOCAL_DIR / f)
            , "ign"       : f in ign
            , "up"        : f in up and f in local
            , "down"      : f in down and f in remote
            , "lv"        : lv.get(f)
            , "rv"        : rv.get(f)
            , "mt"        : int((WS_DIR / f).stat().st_mtime) if in_ws else None
        })
    return rows


#---------- 화면 상단 상태바 + 보드 전체 데이터 ----------
def MY_STATE(fetch=True):
    sync = MY_SYNC_INFO(fetch)
    last = MY_LOG(n=1)
    return {
          "ready"     : True
        , "sync"      : sync
        , "branches"  : MY_BRANCH_LIST()
        , "merging"   : MY_IS_MERGING()
        , "conflicts" : MY_CONFLICT_FILES()
        , "files"     : MY_SHOW_3TIER(sync)
        , "dirs"      : {t: MY_DIRS(t) for t in TIERS}
        , "last"      : last[0] if last else None
        , "remote_url": MY_MASK(MY_GIT(["remote", "get-url", "origin"], verbose=False)["out"])
    }


#==================================================================================
# [2] 드래그 = git 명령
#==================================================================================
#---------- workspace --> local : add + commit ----------
def MY_WS_TO_LOCAL(files, message=None):
    pairs = []
    for f in files:
        src = MY_SAFE_PATH(WS_DIR, f)
        dst = MY_SAFE_PATH(LOCAL_DIR, f)
        if not src.is_file():
            return {"ok": False, "msg": f"workspace 에 파일이 없습니다: {f}"}
        pairs.append((src, dst))
    if not pairs:
        return {"ok": False, "msg": "드래그한 파일이 없습니다."}

    #------ [0-1].gitignore 에 걸린 파일(_bak_ 백업, .env 등)은 건너뜀 (local_repo 의 .gitignore 기준)
    ignored = set(MY_GIT(["check-ignore", "--"] + files, verbose=False)["out"].splitlines())
    if ignored:
        pairs = [(a, b) for (a, b), f in zip(pairs, files) if f not in ignored]
        files = [f for f in files if f not in ignored]
        if not files:
            return {"ok": False, "msg": f".gitignore 에 등록된 파일이라 저장하지 않았습니다: {sorted(ignored)}"}

    #------ [1]파일 복사
    for src, dst in pairs:
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)

    #------ [2]스테이징
    MY_GIT(["add", "--"] + files)

    #------ [2-1]충돌 해결 중이면 : 남은 충돌이 없을 때만 병합 커밋
    if MY_IS_MERGING():
        left = MY_CONFLICT_FILES()
        if left:
            return {"ok": False, "conflicts": left, "msg": f"아직 충돌이 남은 파일이 있습니다: {left}"}
        res = MY_GIT(["commit", "--no-edit"] if not message else ["commit", "-m", message])
        return {"ok": res["ok"], "msg": "충돌 해결 후 병합 커밋 완료" if res["ok"] else res["err"] or res["out"]}

    #------ [3]바뀐 내용이 없으면 커밋 생략
    staged = MY_GIT(["diff", "--cached", "--name-only"], verbose=False)["out"]
    if not staged:
        return {"ok": True, "msg": "변경된 내용이 없어 커밋하지 않았습니다."}

    #------ [4]커밋
    message = message or f"[agent] {', '.join(files)} 수정 ({MY_NOW()})"
    res     = MY_GIT(["commit", "-m", message])
    if not res["ok"]:
        return {"ok": False, "msg": MY_COMMIT_FAIL_MSG(res["err"] or res["out"])}
    v_hash = MY_GIT(["rev-parse", "--short", "HEAD"], verbose=False)["out"]
    msg = f"버전 저장(commit) 완료 [{v_hash}] {message}"
    if ignored:
        msg += f"\n(.gitignore 에 등록되어 제외 : {sorted(ignored)})"
    return {"ok": True, "hash": v_hash, "files": staged.split("\n"), "msg": msg}


#---------- local --> remote : push ----------
def MY_LOCAL_TO_REMOTE():
    if MY_IS_MERGING():
        return {"ok": False, "conflicts": MY_CONFLICT_FILES(), "msg": "충돌 해결 중입니다. 충돌을 먼저 해결하세요."}
    branch = MY_BRANCH_NOW()
    res    = MY_GIT(["push", "-u", "origin", branch])
    if res["ok"]:
        return {"ok": True, "msg": f"원격 저장소({branch})에 올리기(push) 완료"}
    if "rejected" in res["err"] or "fetch first" in res["err"] or "non-fast-forward" in res["err"]:
        return {
              "ok"        : False
            , "need_pull" : True
            , "msg"       : "원격 저장소에 내 컴퓨터에 없는 새 커밋이 있어 거절되었습니다. "
                            "먼저 [remote → local] 가져오기(pull) 후 다시 올리세요."
        }
    return {"ok": False, "msg": MY_PUSH_FAIL_MSG(res["err"])}


#---------- commit 실패 : 작성자 없음 → 쉬운 안내 ----------
def MY_COMMIT_FAIL_MSG(err):
    if re.search(r"Please tell me who you are|empty ident|unable to auto-detect email", err or ""):
        return ("커밋 작성자(이름·이메일)가 없습니다. 자기 PC 의 .env 에 GITHUB_TOKEN (또는 GIT_USER_NAME / GIT_USER_EMAIL) 을 넣고 "
                "⚙️ 설정 > 4. 커밋 작성자 [.env 다시 읽기] 를 누르세요.")
    return err

#---------- push 거절 이유 → 쉬운 안내 (권한 / 인증) ----------
def MY_PUSH_FAIL_MSG(err):
    e = err or ""
    if re.search(r"Permission to \S+ denied|returned error: 403|error: 403", e):
        return ("원격 저장소에 쓸 권한이 없습니다. ① 저장소 주인이 내 GitHub 계정을 협업자로 초대했는지 "
                "② 초대를 수락했는지 ③ .env 의 GITHUB_TOKEN 이 내 계정의 토큰(classic, repo 권한)인지 확인하세요. "
                "(⚙️ 설정 > 연결 확인 에서 쓰기 권한을 볼 수 있습니다)\n" + e)
    if re.search(r"could not read Username|Authentication failed|invalid credentials|returned error: 401", e, re.I):
        return ("GitHub 인증에 실패했습니다. .env 의 GITHUB_TOKEN 이 없거나 만료·오타입니다. "
                "토큰을 다시 발급해 .env 에 넣고 ⚙️ 설정 > [.env 다시 읽기] 를 누르세요.\n" + e)
    return e


#---------- remote --> local : pull ----------
def MY_REMOTE_TO_LOCAL():
    if MY_IS_MERGING():
        return {"ok": False, "conflicts": MY_CONFLICT_FILES(), "msg": "충돌 해결 중입니다. 충돌을 먼저 해결하세요."}
    branch    = MY_BRANCH_NOW()
    res       = MY_GIT(["pull", "--no-rebase", "--no-edit", "origin", branch])
    conflicts = MY_CONFLICT_FILES()
    if conflicts:
        return {"ok": False, "conflicts": conflicts, "msg": f"가져오는 중 충돌 발생: {conflicts} (같은 줄을 양쪽에서 수정)"}
    if not res["ok"]:
        if "would be overwritten" in res["err"]:
            return {"ok": False, "msg": "local 에 커밋 안 된 수정 파일이 있어 가져올 수 없습니다. 먼저 workspace → local 로 커밋하세요."}
        if "couldn't find remote ref" in res["err"]:
            return {"ok": False, "msg": f"원격에 {branch} 브랜치가 없습니다. 먼저 local → remote 로 올리세요."}
        return {"ok": False, "msg": res["err"] or res["out"]}
    if "Already up to date" in res["out"]:
        return {"ok": True, "msg": "이미 최신 상태입니다."}
    return {"ok": True, "msg": "원격 저장소의 최신 내용을 가져왔습니다(pull)."}


#---------- local --> workspace : 파일 복사 (다르면 백업 후 덮어쓰기) ----------
def MY_BACKUP_WS(dst):
    v_bak = dst.with_name(f"{dst.stem}_bak_{datetime.now():%Y%m%d%H%M%S}{dst.suffix}")
    shutil.copy2(dst, v_bak)
    return v_bak.name

def MY_LOCAL_TO_WS(files):
    pairs = []
    for f in files:
        src = MY_SAFE_PATH(LOCAL_DIR, f)
        dst = MY_SAFE_PATH(WS_DIR, f)
        if not src.is_file():
            return {"ok": False, "msg": f"local 에 파일이 없습니다: {f}"}
        pairs.append((src, dst))

    backups = []
    for src, dst in pairs:
        if dst.exists() and not MY_SAME(src, dst):
            backups.append(MY_BACKUP_WS(dst))
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)

    msg = f"workspace 로 {len(pairs)}개 파일 복사 완료"
    if backups:
        msg += f" (기존 파일 백업 : {', '.join(backups)})"
    return {"ok": True, "backups": backups, "msg": msg}


#---------- 드래그 방향 --> 함수 매핑 ----------
def MY_ON_DRAG(src, dst, files=None, message=None):
    files = files or []
    if   (src, dst) == ("workspace", "local"):
        return MY_WS_TO_LOCAL(files, message)
    elif (src, dst) == ("local", "remote"):
        return MY_LOCAL_TO_REMOTE()
    elif (src, dst) == ("remote", "local"):
        return MY_REMOTE_TO_LOCAL()
    elif (src, dst) == ("local", "workspace"):
        return MY_LOCAL_TO_WS(files)
    elif (src, dst) == ("workspace", "remote"):     # 2단 건너뛰기 : commit + push
        res1 = MY_WS_TO_LOCAL(files, message)
        if not res1["ok"]:
            return res1
        res2 = MY_LOCAL_TO_REMOTE()
        return {**res2, "msg": res1["msg"] + "\n" + res2["msg"]}
    elif (src, dst) == ("remote", "workspace"):     # pull 후 workspace 까지 복사
        res1 = MY_REMOTE_TO_LOCAL()
        if not res1["ok"]:
            return res1
        res2 = MY_LOCAL_TO_WS(files or MY_FILES("local"))
        return {**res2, "msg": res1["msg"] + "\n" + res2["msg"]}
    return {"ok": False, "msg": f"지원하지 않는 드래그 방향입니다: {src} --> {dst}"}


#==================================================================================
# [3] 버전관리 : 이력 / 비교 / 예전 버전 꺼내기 / 파일 보기
#==================================================================================
#---------- 커밋 이력 ----------
def MY_LOG(file=None, n=30, branch=None):
    args = ["log", f"-{n}", "--pretty=format:%h|%an|%ad|%P|%s", "--date=format:%Y-%m-%d %H:%M"]
    if branch:
        args.append(branch)
    if file:
        args += ["--", file]
    res  = MY_GIT(args, verbose=False)
    rows = []
    if not res["ok"]:
        return rows
    for line in res["out"].splitlines():
        v_hash, author, v_date, parents, msg = line.split("|", 4)
        rows.append({"hash": v_hash, "author": author, "date": v_date,
                     "merge": len(parents.split()) > 1, "msg": msg})
    return rows


#---------- 커밋 1건의 변경 파일 + 내용 ----------
def MY_SHOW_COMMIT(v_hash):
    if not re.fullmatch(r"[0-9a-fA-F]{4,40}", v_hash or ""):
        return {"ok": False, "msg": "잘못된 커밋 해시입니다."}
    stat  = MY_GIT(["show", "--stat", "--format=%H%n%an%n%ad%n%s", "--date=format:%Y-%m-%d %H:%M", v_hash], verbose=False)
    patch = MY_GIT(["show", "--format=", "--first-parent", "-m", v_hash], verbose=False)
    files = MY_GIT(["show", "--name-only", "--format=", "--first-parent", "-m", v_hash], verbose=False)
    if not stat["ok"]:
        return {"ok": False, "msg": "커밋을 찾을 수 없습니다."}
    head = stat["out"].split("\n", 4)
    return {
          "ok"    : True
        , "hash"  : head[0][:7]
        , "author": head[1] if len(head) > 1 else ""
        , "date"  : head[2] if len(head) > 2 else ""
        , "msg"   : head[3] if len(head) > 3 else ""
        , "files" : sorted({f for f in files["out"].split("\n") if f})
        , "patch" : patch["out"][:MAX_VIEW]
    }


#---------- 두 버전 비교 ----------
def MY_DIFF(file=None, old="HEAD~1", new="HEAD"):
    args = ["diff", old, new]
    if file:
        args += ["--", file]
    return MY_GIT(args, verbose=False)["out"]


#---------- workspace 파일과 local 파일 비교 (커밋 전 미리보기) ----------
def MY_DIFF_WS(file):
    ws    = MY_SAFE_PATH(WS_DIR, file)
    local = MY_SAFE_PATH(LOCAL_DIR, file)
    if not ws.exists():
        return ""
    if not local.exists():
        return "(새 파일)\n" + ws.read_text(encoding="utf-8", errors="replace")[:MAX_VIEW]
    #------ git_agent_dir 기준 상대경로로 비교 → a/local_repo/파일  b/workspace/파일 로 표시 (차이가 있으면 종료코드 1)
    try:
        base = Path(os.path.commonpath([ws.resolve(), local.resolve()]))
        a, b = local.relative_to(base).as_posix(), ws.relative_to(base).as_posix()
    except ValueError:                                          # 드라이브가 다르면 절대경로로 비교
        base, a, b = LOCAL_DIR, local.as_posix(), ws.as_posix()
    res = MY_GIT(["diff", "--no-index", "--", a, b], cwd=base, verbose=False)
    return res["out"][:MAX_VIEW]


#---------- 예전 버전 꺼내기 : git show 해시:파일 --> workspace ----------
def MY_RESTORE_TO_WS(v_hash, file):
    res = MY_GIT(["show", f"{v_hash}:{file}"])
    if not res["ok"]:
        return {"ok": False, "msg": f"해당 버전에 파일이 없습니다: {v_hash}:{file}"}
    dst    = MY_SAFE_PATH(WS_DIR, file)
    backup = MY_BACKUP_WS(dst) if dst.exists() else None
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_text(res["out"] + "\n", encoding="utf-8")
    msg = f"{v_hash} 버전의 {file} 을 workspace 로 꺼냈습니다."
    if backup:
        msg += f" (기존 파일 백업 : {backup})"
    return {"ok": True, "backup": backup, "msg": msg}


#---------- 브랜치 / 머지 흐름 그래프 ----------
def MY_GRAPH(n=40):
    return MY_GIT(["log", "--oneline", "--graph", "--all", "--decorate", f"-{n}"], verbose=False)["out"]


#---------- 단계별 파일 내용 보기 ----------
def MY_READ_FILE(tier, file):
    if tier == "remote":
        res = MY_GIT(["show", f"origin/{MY_BRANCH_NOW()}:{file}"], verbose=False)       # origin(Bare/GitHub) 기준
        if not res["ok"]:
            return None
        return res["out"][:MAX_VIEW]
    base = WS_DIR if tier == "workspace" else LOCAL_DIR
    path = MY_SAFE_PATH(base, file)
    if not path.is_file():
        return None
    return path.read_text(encoding="utf-8", errors="replace")[:MAX_VIEW]


#==================================================================================
# [4] 브랜치 / 머지
#==================================================================================
def MY_BRANCH_LIST():
    res = MY_GIT(["branch", "--format=%(refname:short)"], verbose=False)
    now = MY_BRANCH_NOW()
    return [{"branch": b, "current": b == now} for b in res["out"].splitlines() if b]

def MY_BRANCH_CREATE(name, start=None):
    if not name or not MY_GIT(["check-ref-format", "--branch", name], verbose=False)["ok"]:
        return {"ok": False, "msg": f"브랜치 이름으로 쓸 수 없습니다: {name} (공백, .., ~ ^ : 등 사용 불가)"}
    if MY_IS_MERGING():
        return {"ok": False, "msg": "충돌 해결 중에는 브랜치를 만들 수 없습니다."}
    if start and not MY_GIT(["rev-parse", "--verify", "--quiet", f"refs/heads/{start}"], verbose=False)["ok"]:
        return {"ok": False, "msg": f"시작 브랜치를 찾을 수 없습니다: {start}"}
    # git switch -c <새 브랜치> [<시작 브랜치>] : 시작 브랜치의 마지막 커밋에서 갈라져 나옴 (파일도 그 버전 그대로)
    res = MY_GIT(["switch", "-c", name] + ([start] if start else []))
    if not res["ok"]:
        if "already exists" in res["err"]:
            return {"ok": False, "msg": f"이미 있는 브랜치입니다: {name}"}
        if "would be overwritten" in res["err"]:
            return {"ok": False, "msg": "커밋 안 된 수정이 있어 이동할 수 없습니다. 먼저 workspace → local 로 커밋하세요."}
        return {"ok": False, "msg": res["err"]}
    frm = start or "현재 브랜치"
    return {"ok": True, "msg": f"브랜치 {name} 생성 후 이동 ({frm} 의 마지막 버전에서 시작 : 파일이 그대로 복사된 상태)"}

def MY_SWITCH(name):
    if MY_IS_MERGING():
        return {"ok": False, "msg": "충돌 해결 중에는 브랜치를 이동할 수 없습니다."}
    res = MY_GIT(["switch", name])
    if res["ok"]:
        return {"ok": True, "msg": f"{name} 브랜치로 이동 (local 파일이 {name} 버전으로 바뀌었습니다)"}
    if "would be overwritten" in res["err"]:
        return {"ok": False, "msg": "커밋 안 된 수정이 있어 이동할 수 없습니다. 먼저 workspace → local 로 커밋하세요."}
    return {"ok": False, "msg": res["err"]}

def MY_BRANCH_DELETE(name):
    if name == MY_BRANCH_NOW():
        return {"ok": False, "msg": "현재 브랜치는 삭제할 수 없습니다. 다른 브랜치로 이동 후 삭제하세요."}
    res = MY_GIT(["branch", "-d", name])
    if res["ok"]:
        return {"ok": True, "msg": f"브랜치 {name} 삭제"}
    if "not fully merged" in res["err"]:
        return {"ok": False, "msg": f"{name} 은 아직 머지되지 않은 커밋이 있어 삭제하지 않았습니다."}
    return {"ok": False, "msg": res["err"]}

def MY_MERGE(src, into="main"):
    if MY_BRANCH_NOW() != into:
        res = MY_SWITCH(into)
        if not res["ok"]:
            return res
    res       = MY_GIT(["merge", "--no-edit", src])
    conflicts = MY_CONFLICT_FILES()
    if conflicts:
        return {"ok": False, "conflicts": conflicts, "msg": f"{src} --> {into} 병합 중 충돌 발생: {conflicts}"}
    if not res["ok"]:
        return {"ok": False, "msg": res["err"] or res["out"]}
    if "Already up to date" in res["out"]:
        kind = "이미 반영되어 있음"
    elif "Fast-forward" in res["out"]:
        kind = "Fast-forward : 앞으로 당기기"
    else:
        kind = "머지 커밋 생성"
    return {"ok": True, "msg": f"{src} --> {into} 병합 완료 ({kind})"}


#==================================================================================
# [4-1] 브랜치 바 (3단 보드 위) : 브랜치별 main 대비 앞섬/뒤짐 · push 여부 · 머지 여부
#==================================================================================
#---------- 기준 브랜치 : main → master → 현재 브랜치 ----------
def MY_BASE_BRANCH():
    for b in ("main", "master"):
        if MY_GIT(["rev-parse", "--verify", "--quiet", f"refs/heads/{b}"], verbose=False)["ok"]:
            return b
    return MY_BRANCH_NOW() or "main"

#---------- A...B 의 (A에만, B에만) 커밋 수 ----------
def MY_LR_COUNT(a, b):
    # git rev-list --left-right --count A...B (양쪽에만 있는 커밋 수)
    res = MY_GIT(["rev-list", "--left-right", "--count", f"{a}...{b}"], verbose=False)
    try:
        x, y = res["out"].split()
        return int(x), int(y)
    except ValueError:
        return None, None

def MY_BRANCHES_INFO():
    base = MY_BASE_BRANCH()
    now  = MY_BRANCH_NOW()
    # git for-each-ref : 브랜치 이름 · 마지막 커밋 시각 · 작성자 · 메시지 한 번에
    fmt  = "%(refname:short)%1f%(committerdate:unix)%1f%(authorname)%1f%(subject)"
    def refs(ns):
        res = MY_GIT(["for-each-ref", ns, f"--format={fmt}"], verbose=False)
        out = []
        for line in res["out"].splitlines():
            p = line.split("\x1f")
            if len(p) >= 4:
                out.append({"name": p[0], "t": int(p[1] or 0), "author": p[2], "subject": p[3]})
        return out
    remotes = {r["name"][len("origin/"):]: r for r in refs("refs/remotes/origin")
               if r["name"].startswith("origin/") and r["name"] != "origin/HEAD"}
    local, names = [], set()
    for r in refs("refs/heads"):
        b = r["name"]; names.add(b)
        behind, ahead = MY_LR_COUNT(base, b) if b != base else (0, 0)
        pushed   = b in remotes
        unpushed = None
        if pushed:
            unpushed = MY_LR_COUNT(f"origin/{b}", b)[1]
        local.append(dict(r, branch=b, current=b == now, base=b == base
                          , ahead=ahead, behind=behind, merged=(b != base and ahead == 0)
                          , pushed=pushed, unpushed=unpushed))
    remote_only = []
    for b, r in remotes.items():
        if b in names:
            continue
        behind, ahead = MY_LR_COUNT(base, f"origin/{b}")
        remote_only.append(dict(r, branch=b, ahead=ahead, behind=behind, merged=ahead == 0))
    #------ 정렬 : 현재 → main → 머지 안 된 것(최근 순) → 머지된 것(흐리게)
    local.sort(key=lambda x: (not x["current"], not x["base"], x["merged"], -x["t"]))
    remote_only.sort(key=lambda x: -x["t"])
    return {"base": base, "current": now, "merging": MY_IS_MERGING()
            , "local": local, "remote_only": remote_only
            , "github": bool(GH_RE.search(MY_CLEAN_URL(MY_GIT(["remote", "get-url", "origin"], verbose=False)["out"])))}

#---------- 머지 미리보기 : 커밋 / 바뀌는 파일 / 충돌 예상 (실제 머지 안 함) ----------
def MY_MERGE_PREVIEW(src, into=None):
    into = into or MY_BASE_BRANCH()
    for b in (src, into):
        if not b or not MY_GIT(["rev-parse", "--verify", "--quiet", b], verbose=False)["ok"]:
            return {"ok": False, "msg": f"브랜치를 찾을 수 없습니다: {b}"}
    if src == into:
        return {"ok": False, "msg": "같은 브랜치끼리는 합칠 수 없습니다."}
    # git log into..src : src 에만 있는 커밋 (합치면 into 에 들어올 것)
    res = MY_GIT(["log", f"{into}..{src}", "--format=%h%x1f%an%x1f%at%x1f%s", "-n", "50"], verbose=False)
    commits = []
    for line in res["out"].splitlines():
        p = line.split("\x1f")
        if len(p) == 4:
            commits.append({"hash": p[0], "author": p[1], "t": int(p[2] or 0), "msg": p[3]})
    # git diff --name-status into...src : 갈라진 지점 이후 src 가 바꾼 파일
    res   = MY_GIT(["diff", "--name-status", f"{into}...{src}"], verbose=False)
    files = []
    for line in res["out"].splitlines():
        p = line.split("\t")
        if len(p) >= 2:
            files.append({"st": p[0][:1], "file": p[-1]})
    # git merge-tree --write-tree : 작업 폴더를 건드리지 않고 머지를 연습 → 충돌 파일 예측
    res = MY_GIT(["merge-tree", "--write-tree", "--name-only", "--no-messages", into, src], verbose=False)
    lines = res["out"].splitlines()
    if res["ok"]:
        conflicts = []
    elif lines and re.fullmatch(r"[0-9a-f]{40,64}", lines[0].strip()):
        conflicts = sorted({l for l in lines[1:] if l.strip()})
    else:
        conflicts = None                              # 예측 실패 (오래된 git 등) → 모름
    behind, ahead = MY_LR_COUNT(into, src)
    return {"ok": True, "src": src, "into": into, "commits": commits, "files": files
            , "conflicts": conflicts, "ahead": ahead, "behind": behind, "merged": ahead == 0
            , "fast_forward": behind == 0 and ahead > 0}

#---------- 여러 브랜치 차례로 머지 : 충돌 나면 거기서 멈춤 ----------
def MY_MERGE_MANY(srcs, into=None):
    into = into or MY_BASE_BRANCH()
    srcs = [s for s in dict.fromkeys(srcs or []) if s and s != into]
    if not srcs:
        return {"ok": False, "msg": "합칠 브랜치를 골라 주세요."}
    if MY_IS_MERGING():
        return {"ok": False, "msg": "충돌 해결 중입니다. 충돌을 먼저 해결하세요.", "remaining": srcs}
    done, msgs = [], []
    for i, s in enumerate(srcs):
        res = MY_MERGE(s, into)
        msgs.append(res["msg"])
        if not res["ok"]:
            return {"ok": False, "merged": done, "failed": s, "remaining": srcs[i + 1:]
                    , "conflicts": res.get("conflicts", []), "msg": "\n".join(msgs)}
        done.append(s)
    return {"ok": True, "merged": done, "remaining": [], "msg": "\n".join(msgs)}

#---------- 팀원 브랜치 가져오기 : origin/x 를 따라가는 로컬 브랜치 만들기 ----------
def MY_BRANCH_TRACK(name):
    if MY_IS_MERGING():
        return {"ok": False, "msg": "충돌 해결 중에는 브랜치를 가져올 수 없습니다."}
    # git switch -c x --track origin/x
    res = MY_GIT(["switch", "-c", name, "--track", f"origin/{name}"])
    if res["ok"]:
        return {"ok": True, "msg": f"원격 브랜치 origin/{name} 을 가져와 {name} 으로 이동했습니다."}
    if "would be overwritten" in res["err"]:
        return {"ok": False, "msg": "커밋 안 된 수정이 있어 이동할 수 없습니다. 먼저 workspace → local 로 커밋하세요."}
    if "already exists" in res["err"]:
        return {"ok": False, "msg": f"이미 같은 이름의 로컬 브랜치가 있습니다: {name}"}
    return {"ok": False, "msg": res["err"]}


#==================================================================================
# [4-2] PR 로 올리기 : 브랜치 push → GitHub 의 PR 만들기 화면 주소를 돌려줌
#       (GitHub API 로 PR 을 직접 만들지 않음 : 제목·설명 확인 후 사용자가 GitHub 에서 [Create pull request])
#==================================================================================
def MY_PUSH_BRANCH(branch):
    # git push -u origin <branch>
    return MY_GIT(["push", "-u", "origin", branch])

def MY_PR_COMPARE_URL(url, base, branch):
    m = GH_RE.search(MY_CLEAN_URL(url or ""))
    if not m:
        return None
    q = urllib.parse.quote
    return f"https://github.com/{m[1]}/{m[2]}/compare/{q(base, safe='/')}...{q(branch, safe='/')}?expand=1"

def MY_PR(branch, base=None):
    base   = base or MY_BASE_BRANCH()
    branch = (branch or "").strip()
    if not branch or not MY_GIT(["rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"], verbose=False)["ok"]:
        return {"ok": False, "msg": f"로컬 브랜치를 찾을 수 없습니다: {branch}"}
    if branch == base:
        return {"ok": False, "msg": f"{base} 자체는 PR 로 올릴 수 없습니다. 작업용 브랜치를 만들어 거기서 PR 을 여세요."}
    url = MY_PR_COMPARE_URL(MY_GIT(["remote", "get-url", "origin"], verbose=False)["out"], base, branch)
    if not url:
        return {"ok": False, "msg": "원격 저장소(origin)가 GitHub 주소가 아니라서 PR 화면을 열 수 없습니다. ⚙️ 설정 > 2. 원격 주소를 확인하세요."}
    if MY_IS_MERGING():
        return {"ok": False, "msg": "충돌 해결 중입니다. 충돌을 먼저 해결하세요."}
    _, ahead = MY_LR_COUNT(base, branch)
    if not ahead:
        return {"ok": False, "msg": f"{branch} 에 {base} 에 없는 새 커밋이 없어 PR 로 올릴 내용이 없습니다."}
    res = MY_PUSH_BRANCH(branch)
    if not res["ok"]:
        if "rejected" in res["err"] or "non-fast-forward" in res["err"]:
            return {"ok": False, "msg": f"원격의 {branch} 에 내 컴퓨터에 없는 커밋이 있어 거절되었습니다. {branch} 로 이동 후 pull 하고 다시 시도하세요."}
        return {"ok": False, "msg": MY_PUSH_FAIL_MSG(res["err"])}
    return {"ok": True, "url": url, "branch": branch, "base": base
            , "msg": f"{branch} 를 원격에 올렸습니다 (push). GitHub 에서 PR 제목·설명을 확인하고 [Create pull request] 를 누르세요."}


#==================================================================================
# [5] 충돌 해결
#==================================================================================
CONFLICT_RE = re.compile(r"^<<<<<<< ([^\n]*)\n(.*?)^=======\n(.*?)^>>>>>>> ([^\n]*)\n?", re.S | re.M)

def MY_PARSE_CONFLICT(file):
    text   = MY_SAFE_PATH(LOCAL_DIR, file).read_text(encoding="utf-8", errors="replace")
    blocks = [
        {"ours_label": m[1], "ours": m[2], "theirs": m[3], "theirs_label": m[4]}
        for m in CONFLICT_RE.finditer(text)
    ]
    return {"file": file, "text": text, "blocks": blocks}

def MY_MERGE_TEXT(text, how):
    def pick(m):
        if   how == "ours"   : return m[2]
        elif how == "theirs" : return m[3]
        elif how == "both"   : return m[2] + m[3]
        raise ValueError(f"how 는 ours/theirs/both 중 하나: {how}")
    return CONFLICT_RE.sub(pick, text)

#---------- AI 충돌 해결 제안 ----------
def MY_AI_RESOLVE(file):
    info = MY_PARSE_CONFLICT(file)
    MY_PEROSONA = "너는 git 병합 충돌을 해결하는 10년차 시니어 개발자이다."
    res = client.messages.create(
          model=MODEL_FAST
        , max_tokens=8000
        , system=MY_PEROSONA
        , messages=[{  "role": "user"
                     , "content": f"""아래는 git 병합 충돌이 난 파일 {file} 의 전체 내용이다.
                                    1. <<<<<<< ======= >>>>>>> 충돌 표시를 모두 없애고 양쪽 변경 의도를 최대한 살려 하나로 합쳐라.
                                    2. 한쪽만 선택해야 하는 경우 theirs 쪽에 주석으로 남겨라.
                                    3. 설명 없이 최종 파일 내용만 <merged></merged> 태그 안에 출력하라.
                                    <file>{info['text']}</file>
                                 """
                    }]
    )
    m = re.search(r"<merged>\n?(.*?)</merged>", MY_TEXT(res), re.S)
    return m[1] if m else MY_TEXT(res)

#---------- 충돌 해결 --> git add ----------
def MY_RESOLVE(file, how="ours", content=None):
    if file not in MY_CONFLICT_FILES():
        return {"ok": False, "msg": f"충돌 중인 파일이 아닙니다: {file}"}
    path = MY_SAFE_PATH(LOCAL_DIR, file)
    if content is not None:
        new_text, how = content, "직접수정"
    elif how == "ai":
        new_text = MY_AI_RESOLVE(file)
    else:
        new_text = MY_MERGE_TEXT(path.read_text(encoding="utf-8", errors="replace"), how)

    if CONFLICT_RE.search(new_text):
        return {"ok": False, "msg": "아직 충돌 표시(<<<<<<<)가 남아 있습니다."}

    path.write_text(new_text, encoding="utf-8")
    MY_GIT(["add", "--", file])
    left = MY_CONFLICT_FILES()
    msg  = f"{file} 충돌 해결({how})"
    msg += f" / 남은 충돌 : {left}" if left else " / 모든 충돌 해결 --> [병합 마무리] 를 누르세요"
    return {"ok": True, "left": left, "msg": msg}

def MY_MERGE_FINISH(message=None):
    left = MY_CONFLICT_FILES()
    if left:
        return {"ok": False, "conflicts": left, "msg": f"아직 해결 안 된 충돌 : {left}"}
    if not MY_IS_MERGING():
        return {"ok": True, "msg": "진행 중인 병합이 없습니다."}
    res = MY_GIT(["commit", "--no-edit"] if not message else ["commit", "-m", message])
    return {"ok": res["ok"], "msg": "병합 커밋 완료" if res["ok"] else res["err"] or res["out"]}

def MY_MERGE_ABORT():
    if not MY_IS_MERGING():
        return {"ok": True, "msg": "진행 중인 병합이 없습니다."}
    res = MY_GIT(["merge", "--abort"])
    return {"ok": res["ok"], "msg": "병합을 취소하고 이전 상태로 되돌렸습니다." if res["ok"] else res["err"]}


#==================================================================================
# [6] 실습 : 팀원 시뮬레이션 (원격 충돌 만들기)
#==================================================================================
def MY_MATE_SETUP():
    v_origin = MY_GIT(["remote", "get-url", "origin"], verbose=False)["out"].strip()    # 내 local_repo 와 같은 원격
    if not (MATE_DIR / ".git").exists():
        MY_GIT(["clone", v_origin, str(MATE_DIR)], cwd=AGENT_DIR)
        MY_GIT(["config", "user.name",  "teammate"], cwd=MATE_DIR)
        MY_GIT(["config", "user.email", "teammate@example.com"], cwd=MATE_DIR)
    MY_GIT(["remote", "set-url", "origin", v_origin], cwd=MATE_DIR)                     # 원격을 바꿨으면 팀원도 따라감
    branch = MY_BRANCH_NOW() or "main"
    MY_GIT(["fetch", "origin"], cwd=MATE_DIR)
    MY_GIT(["switch", branch], cwd=MATE_DIR)
    MY_GIT(["reset", "--hard", f"origin/{branch}"], cwd=MATE_DIR)    # 팀원 저장소(실습용)만 원격과 똑같이 맞춤
    return branch

def MY_MATE_PUSH(file, content):
    branch = MY_MATE_SETUP()
    path   = MY_SAFE_PATH(MATE_DIR, file)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    MY_GIT(["add", "--", file], cwd=MATE_DIR)
    res = MY_GIT(["commit", "-m", f"팀원 : {file} 수정"], cwd=MATE_DIR)
    if not res["ok"]:
        return {"ok": False, "msg": "팀원 쪽에서 바뀐 내용이 없습니다."}
    res = MY_GIT(["push", "origin", branch], cwd=MATE_DIR)
    if not res["ok"]:
        return {"ok": False, "msg": res["err"]}
    return {"ok": True, "msg": f"팀원이 {file} 을 수정해서 원격({branch})에 먼저 올렸습니다. 이제 같은 파일을 수정해서 올려 보세요."}


#==================================================================================
# [7] AI 에이전트 (툴 정의 / 툴 함수 / Agent Loop)
#==================================================================================
TOOLS = [
            {
                  "name": "MY_CALL_STATUS"
                , "description": """3단(workspace/local/remote) 파일 현황, 현재 브랜치, 원격과의 차이(ahead=push 필요, behind=pull 필요),
                                    충돌 여부를 조회한다. 작업 전/후 상태 확인에 사용한다."""
                , "input_schema": {
                                       "type": "object"
                                      , "properties": {}
                                   }
            }
            , {
                  "name": "MY_CALL_DRAG"
                , "description": """사용자의 파일 드래그를 git 작업으로 실행한다.
                                    workspace->local : add+commit / local->remote : push / remote->local : pull
                                    local->workspace : 파일 복사 / workspace->remote : commit+push / remote->workspace : pull+복사
                                    files 는 workspace 기준 상대경로 목록, message 는 커밋 메시지(한국어, 변경 내용 요약)."""
                , "input_schema": {
                                       "type": "object"
                                      , "properties": {"src"     : {"type": "string", "enum": TIERS}
                                                      ,"dst"     : {"type": "string", "enum": TIERS}
                                                      ,"files"   : {"type": "array" , "items": {"type": "string"}}
                                                      ,"message" : {"type": "string"}
                                                      }
                                      , "required": ["src", "dst"]
                                   }
              }
            , {
                  "name": "MY_CALL_LOG"
                , "description": "커밋 이력(해시, 작성자, 일시, 메시지)을 조회한다. file 을 주면 해당 파일의 이력만 조회한다."
                , "input_schema": {
                                       "type": "object"
                                      , "properties": {"file" : {"type": "string"}
                                                      ,"n"    : {"type": "integer"}
                                                      }
                                   }
              }
            , {
                  "name": "MY_CALL_RESTORE"
                , "description": "특정 커밋(hash) 시점의 파일을 workspace 로 꺼낸다. 기존 파일은 백업되고 이력은 지워지지 않는다."
                , "input_schema": {
                                       "type": "object"
                                      , "properties": {"hash" : {"type": "string"}
                                                      ,"file" : {"type": "string"}
                                                      }
                                      , "required": ["hash", "file"]
                                   }
              }
            , {
                  "name": "MY_CALL_BRANCH"
                , "description": "브랜치 목록 조회(list), 생성 후 이동(create), 이동(switch), 삭제(delete, 머지된 브랜치만)를 한다. create 는 start(시작 브랜치, 보통 main)의 마지막 버전에서 갈라진다 (생략하면 지금 브랜치에서)."
                , "input_schema": {
                                       "type": "object"
                                      , "properties": {"action" : {"type": "string", "enum": ["list", "create", "switch", "delete"]}
                                                      ,"name"   : {"type": "string"}
                                                      ,"start"  : {"type": "string", "description": "create 할 때 시작 브랜치 (새 기능은 보통 main)"}
                                                      }
                                      , "required": ["action"]
                                   }
              }
            , {
                  "name": "MY_CALL_MERGE"
                , "description": "src 브랜치를 into 브랜치(기본 main)에 병합한다. 충돌이 나면 충돌 파일 목록을 돌려준다."
                , "input_schema": {
                                       "type": "object"
                                      , "properties": {"src"  : {"type": "string"}
                                                      ,"into" : {"type": "string"}
                                                      }
                                      , "required": ["src"]
                                   }
              }
            , {
                  "name": "MY_CALL_CONFLICT"
                , "description": """충돌을 처리한다. show : 충돌 내용(ours=내 것, theirs=가져온 것) 보기
                                    resolve : file 을 how(ours/theirs/both/ai) 방식으로 해결
                                    finish : 모든 충돌 해결 후 병합 커밋 / abort : 병합 취소"""
                , "input_schema": {
                                       "type": "object"
                                      , "properties": {"action" : {"type": "string", "enum": ["show", "resolve", "finish", "abort"]}
                                                      ,"file"   : {"type": "string"}
                                                      ,"how"    : {"type": "string", "enum": ["ours", "theirs", "both", "ai"]}
                                                      }
                                      , "required": ["action"]
                                   }
              }
        ]

#-----------------------------------------------
# 툴 이름 --> 실제 함수
#-----------------------------------------------
def tool_status():
    sync = MY_SYNC_INFO()
    return MY_JSON({
          "sync"      : sync
        , "merging"   : MY_IS_MERGING()
        , "conflicts" : MY_CONFLICT_FILES()
        , "files"     : [{k: v for k, v in r.items() if k not in ("lv", "rv", "mt")} for r in MY_SHOW_3TIER(sync)]    # 에이전트에는 버전 정보 제외 (토큰 절약)
    })

def tool_branch(action, name=None, start=None):
    if   action == "list"   : return MY_JSON(MY_BRANCH_LIST())
    elif action == "create" : return MY_JSON(MY_BRANCH_CREATE(name, start))
    elif action == "switch" : return MY_JSON(MY_SWITCH(name))
    elif action == "delete" : return MY_JSON(MY_BRANCH_DELETE(name))
    return MY_JSON({"ok": False, "msg": f"알 수 없는 action : {action}"})

def tool_conflict(action, file=None, how="ours"):
    if action == "show":
        files = [file] if file else MY_CONFLICT_FILES()
        return MY_JSON([MY_PARSE_CONFLICT(f) for f in files])
    elif action == "resolve":
        return MY_JSON(MY_RESOLVE(file, how))
    elif action == "finish":
        return MY_JSON(MY_MERGE_FINISH())
    elif action == "abort":
        return MY_JSON(MY_MERGE_ABORT())
    return MY_JSON({"ok": False, "msg": f"알 수 없는 action : {action}"})

TOOL_FUNCS = {
                  "MY_CALL_STATUS"   : lambda x: tool_status()
                , "MY_CALL_DRAG"     : lambda x: MY_JSON(MY_ON_DRAG(x["src"], x["dst"], x.get("files"), x.get("message")))
                , "MY_CALL_LOG"      : lambda x: MY_JSON(MY_LOG(x.get("file"), x.get("n", 10)))
                , "MY_CALL_RESTORE"  : lambda x: MY_JSON(MY_RESTORE_TO_WS(x["hash"], x["file"]))
                , "MY_CALL_BRANCH"   : lambda x: tool_branch(x["action"], x.get("name"), x.get("start"))
                , "MY_CALL_MERGE"    : lambda x: MY_JSON(MY_MERGE(x["src"], x.get("into", "main")))
                , "MY_CALL_CONFLICT" : lambda x: tool_conflict(x["action"], x.get("file"), x.get("how", "ours"))
             }

def MY_EXECUTE_TOOL(name, input_dict=None):
    return TOOL_FUNCS[name](input_dict or {})


GIT_SYSTEM = """너는 git 명령을 어려워하는 초보자를 돕는 'Git 에이전트'다.
1. 작업 전 MY_CALL_STATUS 로 3단(workspace/local/remote) 상태를 먼저 확인하라.
2. 3단 구조 : workspace(일반 작업폴더) --> local(로컬 저장소, commit) --> remote(원격 저장소, push)
3. push 가 거절되면 remote->local 가져오기(pull) 후 다시 push 하라.
4. 충돌이 나면 MY_CALL_CONFLICT show 로 내용을 확인하고, 사용자가 해결 방법을 지정하지 않았으면 'ai' 로 양쪽 의도를 합쳐 해결하라.
   충돌 해결(finish) 후에는 workspace 에서 다시 드래그하지 마라. workspace 파일은 충돌 전 예전 내용이라 해결 결과를 덮어쓴다.
   반드시 local->remote 로 push 하고, local->workspace 로 해결된 파일을 꺼내 workspace 를 최신으로 맞춰라.
5. force push, reset --hard, 브랜치 강제삭제 등 기록을 지우는 작업은 절대 하지 않는다.
6. 마지막에 실행한 작업과 결과를 git 용어 대신 쉬운 한국어 마크다운으로 5줄 이내로 설명하라."""


#---------- Agent Loop : 툴 사용 --> 결과 전달 --> 반복 (화면 표시용 logs 반환) ----------
def MY_AGENT_LOOP(user_msg, tools=TOOLS, system=GIT_SYSTEM, max_turns=15, model=MODEL_FAST):
    message_history = [{"role": "user", "content": user_msg}]
    logs = []

    for turn in range(max_turns):
        res = client.messages.create(
              model=model
            , max_tokens=16000
            , messages=message_history
            , system=system
            , tools=tools
        )
        message_history.append({"role": "assistant", "content": res.content})

        # 사용자 질문이 툴을 사용하지 않아도 되는 경우
        if res.stop_reason != "tool_use":
            return MY_TEXT(res), logs

        # 사용자 질문이 툴을 사용해야 하는 경우
        tool_res_list = []
        for b in res.content:
            if b.type != "tool_use":
                continue
            try:
                out    = MY_EXECUTE_TOOL(b.name, b.input)
                is_err = False
            except Exception as e:
                out    = f"Error: {e}"
                is_err = True

            logs.append({"turn": turn, "name": b.name, "input": b.input, "output": str(out)[:600], "error": is_err})
            tool_res_list.append({
                  "type"        : "tool_result"
                , "tool_use_id" : b.id
                , "content"     : str(out)
                , "is_error"    : is_err
            })
        message_history.append({"role": "user", "content": tool_res_list})

    return "최대 반복 횟수 초과", logs


#---------- AI 커밋 메시지 제안 ----------
def MY_AI_COMMIT_MSG(files):
    diff = "\n".join(MY_DIFF_WS(f) for f in files)[:20000]
    res  = client.messages.create(
          model=MODEL_FAST
        , max_tokens=200
        , system="너는 git 커밋 메시지를 작성하는 개발자이다."
        , messages=[{  "role": "user"
                     , "content": f"""아래 변경 내용을 보고 한국어 커밋 메시지를 한 줄(50자 이내)로 작성하라.
                                    설명 없이 메시지만 출력하라.
                                    <diff>{diff}</diff>"""
                    }]
    )
    return MY_TEXT(res).strip().strip('"').splitlines()[0] if MY_TEXT(res).strip() else ""


#==================================================================================
# 화면 : 공통 레이아웃 / ajax 부분 페이지
#   http://127.0.0.1:9991/
#   http://127.0.0.1:9991/page/board
#==================================================================================
PAGES = ["board", "history", "branch", "conflict", "agent", "settings"]

#---------- 공통 레이아웃 화면 (본문은 ajax 로 불러옴) ----------
@app.route("/")
def index_page():
    v_page = request.args.get("page", "board")
    if v_page not in PAGES:
        v_page = "board"
    return render_template("index.html", MYPAGE=v_page)


#---------- ajax 페이지 이동 : 메뉴별 부분 템플릿(_xxx.html) 반환 ----------
@app.route("/page/<v_name>")
def partial_page(v_name):
    if v_name not in PAGES:
        abort(404)
    return render_template(f"_{v_name}.html")


#==================================================================================
# API : 3단 상태
#   http://127.0.0.1:9991/api/state
#==================================================================================
#---------- 3단 파일 현황 + 브랜치 + ahead/behind + 충돌 ----------
@app.route("/api/state")
def api_state():
    if not MY_READY():
        return jsonify({"ready": False, "msg": "3단 폴더가 준비되지 않았습니다. ⚙️ 설정에서 경로를 지정하고 저장소를 내려받거나(clone) 새로 만드세요(init)."})
    v_fetch = request.args.get("fetch", "1") == "1"
    with LOCK:
        return jsonify(MY_STATE(v_fetch))


#---------- 단계별 파일 내용 보기 ----------
#   http://127.0.0.1:9991/api/file?tier=workspace&file=main.py
@app.route("/api/file")
def api_file():
    v_tier = request.args.get("tier", "workspace")
    v_file = request.args.get("file", "")
    if v_tier not in TIERS:
        return jsonify({"ok": False, "msg": "잘못된 단계입니다."}), 400
    with LOCK:
        try:
            text = MY_READ_FILE(v_tier, v_file)
        except ValueError as e:
            return jsonify({"ok": False, "msg": str(e)}), 400
        diff = MY_DIFF_WS(v_file) if v_tier == "workspace" and (LOCAL_DIR / v_file).exists() else ""
    if text is None:
        return jsonify({"ok": False, "msg": "파일이 없습니다."}), 404
    return jsonify({"ok": True, "tier": v_tier, "file": v_file, "text": text, "diff": diff})


#---------- workspace 파일 저장 (웹 편집기 / 새 파일) ----------
@app.route("/api/file/save", methods=["POST"])
def api_file_save():
    d      = request.get_json(silent=True) or {}
    v_file = (d.get("file") or "").strip().replace("\\", "/")
    v_text = d.get("text", "")
    try:
        path = MY_SAFE_PATH(WS_DIR, v_file)
    except ValueError as e:
        return jsonify({"ok": False, "msg": str(e)}), 400
    with LOCK:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(v_text, encoding="utf-8")
    return jsonify({"ok": True, "msg": f"workspace/{v_file} 저장 완료"})


#---------- workspace 새 폴더 ----------
@app.route("/api/folder/create", methods=["POST"])
def api_folder_create():
    v_path = MY_CLEAN_REL((request.get_json(silent=True) or {}).get("path", ""))
    if not v_path:
        return jsonify({"ok": False, "msg": "폴더 이름을 확인하세요. (. 으로 시작하는 이름은 사용할 수 없습니다)"}), 400
    path = MY_SAFE_PATH(WS_DIR, v_path)
    if path.exists():
        return jsonify({"ok": False, "msg": f"이미 있는 이름입니다: {v_path}"}), 400
    with LOCK:
        path.mkdir(parents=True)
    return jsonify({"ok": True, "path": v_path, "msg": f"workspace/{v_path} 폴더 생성 (빈 폴더는 파일을 넣어야 git 에 저장됩니다)"})


#---------- workspace 파일 삭제 (workspace 만, 저장소 기록은 그대로) ----------
@app.route("/api/file/delete", methods=["POST"])
def api_file_delete():
    v_file = ((request.get_json(silent=True) or {}).get("file") or "").strip()
    try:
        path = MY_SAFE_PATH(WS_DIR, v_file)
    except ValueError as e:
        return jsonify({"ok": False, "msg": str(e)}), 400
    if not path.is_file():
        return jsonify({"ok": False, "msg": "파일이 없습니다."}), 404
    with LOCK:
        path.unlink()
    return jsonify({"ok": True, "msg": f"workspace/{v_file} 삭제 (local/remote 에는 그대로 남아 있습니다)"})


#---------- 경로 조각별 위험 문자 제거 (한글 유지, 숨김(.)/상위(..) 폴더 제외) ----------
def MY_CLEAN_REL(rel):
    parts = []
    for part in re.split(r"[\\/]+", rel or ""):
        part = re.sub(r'[:*?"<>|\x00-\x1f]', "_", part).strip()
        if not part or part.startswith("."):
            if part:                    # .git / .env / .. 등은 통째로 거부
                return ""
            continue
        parts.append(part)
    return "/".join(parts)


#---------- PC 파일/폴더 드롭 --> workspace 업로드 ----------
#   folder : 업로드할 workspace 안의 폴더 (트리에서 폴더 위에 드롭)
#   paths  : 파일별 상대경로 (탐색기에서 폴더째 드롭한 경우 "폴더/하위/파일")
@app.route("/api/upload", methods=["POST"])
def api_upload():
    v_files  = request.files.getlist("files")
    v_paths  = request.form.getlist("paths")
    v_folder = MY_CLEAN_REL(request.form.get("folder", ""))
    if not v_files:
        return jsonify({"ok": False, "msg": "파일이 없습니다."}), 400
    saved = []
    with LOCK:
        for i, v_file in enumerate(v_files):
            rel = MY_CLEAN_REL(v_paths[i] if i < len(v_paths) and v_paths[i] else Path(v_file.filename or "").name)
            if not rel:
                continue
            rel = f"{v_folder}/{rel}" if v_folder else rel
            try:
                dst = MY_SAFE_PATH(WS_DIR, rel)
            except ValueError:
                continue
            dst.parent.mkdir(parents=True, exist_ok=True)
            v_file.save(dst)
            saved.append(rel)
    if not saved:
        return jsonify({"ok": False, "msg": "저장할 수 있는 파일이 없습니다."}), 400
    return jsonify({"ok": True, "files": saved, "msg": f"workspace 에 {len(saved)}개 파일 업로드"})


#==================================================================================
# API : 드래그 = git 명령
#   POST http://127.0.0.1:9991/api/drag   {src, dst, files, message}
#==================================================================================
#---------- 드래그 실행 (정해진 git 명령 바로 실행 : 빠르고 확실, LLM 비용 없음) ----------
@app.route("/api/drag", methods=["POST"])
def api_drag():
    d       = request.get_json(silent=True) or {}
    v_src   = d.get("src", "")
    v_dst   = d.get("dst", "")
    v_files = d.get("files") or []
    v_msg   = (d.get("message") or "").strip() or None
    if v_src not in TIERS or v_dst not in TIERS or v_src == v_dst:
        return jsonify({"ok": False, "msg": "잘못된 드래그 방향입니다."}), 400
    with LOCK:
        try:
            res = MY_ON_DRAG(v_src, v_dst, v_files, v_msg)
        except ValueError as e:
            return jsonify({"ok": False, "msg": str(e)}), 400
    return jsonify(res)


#---------- 드래그 실패 시 : 에이전트가 원인 확인 + 해결 + 원래 작업 완료 ----------
@app.route("/api/drag/agent", methods=["POST"])
def api_drag_agent():
    d = request.get_json(silent=True) or {}
    user_prompt = f"""사용자가 {d.get('files') or '(전체)'} 을(를) {d.get('src')} 에서 {d.get('dst')} 로 드래그했는데 실패했다.
                     [실패 결과] {MY_JSON(d.get('result') or {})}
                     원인을 확인해 해결한 뒤, 원래 하려던 드래그 작업({d.get('src')} --> {d.get('dst')})의 목적을 끝까지 완료하라.
                     (commit 이 이미 완료된 경우 workspace 에서 다시 드래그하지 말고, 해결 후 local->remote push 만 하라.)"""
    with LOCK:
        try:
            ans, logs = MY_AGENT_LOOP(user_prompt)
        except Exception as e:
            return jsonify({"ok": False, "msg": f"에이전트 실행 실패 : {e}"}), 500
        ok = not MY_IS_MERGING()
    return jsonify({"ok": ok, "answer": ans, "logs": logs})


#---------- AI 커밋 메시지 제안 ----------
@app.route("/api/commit_msg", methods=["POST"])
def api_commit_msg():
    v_files = (request.get_json(silent=True) or {}).get("files") or []
    try:
        with LOCK:
            msg = MY_AI_COMMIT_MSG(v_files)
    except Exception as e:
        return jsonify({"ok": False, "msg": f"AI 메시지 생성 실패 : {e}"}), 500
    return jsonify({"ok": True, "message": msg})


#==================================================================================
# API : 버전 이력
#   http://127.0.0.1:9991/api/log?file=main.py
#   http://127.0.0.1:9991/api/commit/a766f57
#==================================================================================
@app.route("/api/log")
def api_log():
    v_file   = request.args.get("file") or None
    v_branch = request.args.get("branch") or None
    with LOCK:
        return jsonify({"logs": MY_LOG(v_file, 100, v_branch), "graph": MY_GRAPH()})

@app.route("/api/commit/<v_hash>")
def api_commit(v_hash):
    with LOCK:
        return jsonify(MY_SHOW_COMMIT(v_hash))

@app.route("/api/restore", methods=["POST"])
def api_restore():
    d = request.get_json(silent=True) or {}
    with LOCK:
        try:
            return jsonify(MY_RESTORE_TO_WS(d.get("hash", ""), d.get("file", "")))
        except ValueError as e:
            return jsonify({"ok": False, "msg": str(e)}), 400


#==================================================================================
# API : 브랜치 / 머지
#   POST http://127.0.0.1:9991/api/branch   {action, name}
#   POST http://127.0.0.1:9991/api/merge    {src, into}
#==================================================================================
@app.route("/api/branch", methods=["POST"])
def api_branch():
    d        = request.get_json(silent=True) or {}
    v_action = d.get("action", "")
    v_name   = (d.get("name") or "").strip()
    with LOCK:
        if   v_action == "create" : res = MY_BRANCH_CREATE(v_name, (d.get("start") or "").strip() or None)
        elif v_action == "switch" : res = MY_SWITCH(v_name)
        elif v_action == "delete" : res = MY_BRANCH_DELETE(v_name)
        elif v_action == "track"  : res = MY_BRANCH_TRACK(v_name)
        else                      : res = {"ok": False, "msg": f"알 수 없는 action : {v_action}"}
    return jsonify(res)

@app.route("/api/merge", methods=["POST"])
def api_merge():
    d = request.get_json(silent=True) or {}
    with LOCK:
        return jsonify(MY_MERGE(d.get("src", ""), d.get("into") or "main"))

#---------- 브랜치 바 : 로컬 / 원격에만 있는 브랜치 + main 대비 상태 ----------
@app.route("/api/branches")
def api_branches():
    with LOCK:
        if not MY_READY():
            return jsonify({"ok": False, "msg": "3단 폴더가 준비되지 않았습니다."}), 400
        return jsonify(dict(MY_BRANCHES_INFO(), ok=True))

#---------- 머지 미리보기 (실제 머지 안 함) ----------
@app.route("/api/merge/preview", methods=["POST"])
def api_merge_preview():
    d = request.get_json(silent=True) or {}
    with LOCK:
        return jsonify(MY_MERGE_PREVIEW(d.get("src", ""), d.get("into")))

#---------- 여러 브랜치 차례로 머지 ----------
@app.route("/api/merge_many", methods=["POST"])
def api_merge_many():
    d = request.get_json(silent=True) or {}
    with LOCK:
        return jsonify(MY_MERGE_MANY(d.get("srcs") or [], d.get("into")))

#---------- PR 로 올리기 : push 후 GitHub PR 화면 주소 ----------
@app.route("/api/pr", methods=["POST"])
def api_pr():
    d = request.get_json(silent=True) or {}
    with LOCK:
        return jsonify(MY_PR(d.get("branch", ""), d.get("base")))


#==================================================================================
# API : 충돌 해결
#   http://127.0.0.1:9991/api/conflict
#==================================================================================
#---------- 충돌 파일 목록 + 블록(ours/theirs) ----------
@app.route("/api/conflict")
def api_conflict():
    with LOCK:
        files = MY_CONFLICT_FILES()
        return jsonify({
              "merging" : MY_IS_MERGING()
            , "branch"  : MY_BRANCH_NOW()
            , "files"   : [MY_PARSE_CONFLICT(f) for f in files]
        })

#---------- AI 해결 제안 (미리보기, 적용은 resolve 에서 content 로) ----------
@app.route("/api/conflict/ai", methods=["POST"])
def api_conflict_ai():
    v_file = (request.get_json(silent=True) or {}).get("file", "")
    with LOCK:
        if v_file not in MY_CONFLICT_FILES():
            return jsonify({"ok": False, "msg": "충돌 중인 파일이 아닙니다."}), 400
        try:
            merged = MY_AI_RESOLVE(v_file)
        except Exception as e:
            return jsonify({"ok": False, "msg": f"AI 제안 실패 : {e}"}), 500
    return jsonify({"ok": True, "text": merged})

#---------- 해결 적용 : how(ours/theirs/both) 또는 content(직접 수정/AI 제안) ----------
@app.route("/api/conflict/resolve", methods=["POST"])
def api_conflict_resolve():
    d = request.get_json(silent=True) or {}
    with LOCK:
        try:
            return jsonify(MY_RESOLVE(d.get("file", ""), d.get("how", "ours"), d.get("content")))
        except ValueError as e:
            return jsonify({"ok": False, "msg": str(e)}), 400

#---------- 병합 마무리 / 취소 ----------
@app.route("/api/conflict/finish", methods=["POST"])
def api_conflict_finish():
    with LOCK:
        res = MY_MERGE_FINISH()
        #------ 해결된 파일을 workspace 에도 반영할지는 화면에서 선택 (local --> workspace 드래그)
        return jsonify(res)

@app.route("/api/conflict/abort", methods=["POST"])
def api_conflict_abort():
    with LOCK:
        return jsonify(MY_MERGE_ABORT())

#---------- 실습 : 팀원이 먼저 수정 후 push ----------
@app.route("/api/practice/teammate", methods=["POST"])
def api_practice_teammate():
    d      = request.get_json(silent=True) or {}
    v_file = (d.get("file") or "").strip()
    v_text = d.get("text")
    with LOCK:
        if MY_IS_MERGING():
            return jsonify({"ok": False, "msg": "충돌 해결 중입니다. 먼저 마무리하거나 취소하세요."})
        v_origin = MY_GIT(["remote", "get-url", "origin"], verbose=False)["out"]
        if "github.com" in v_origin.lower() and not SETTINGS.get("allow_mate_github"):
            return jsonify({"ok": False, "msg": "원격이 실제 GitHub 저장소라 팀원 시뮬레이션을 막았습니다. (가짜 '팀원' 커밋이 GitHub 에 남음)\n"
                                                "연습용 저장소로 바꾸거나 ⚙️ 설정 > 안전 설정에서 허용하세요."}), 403
        if v_text is None:
            v_text = (MY_READ_FILE("remote", v_file) or "") + f"\n# 팀원 수정 {MY_NOW()}\n"
        try:
            return jsonify(MY_MATE_PUSH(v_file, v_text))
        except ValueError as e:
            return jsonify({"ok": False, "msg": str(e)}), 400


#==================================================================================
# API : AI 에이전트 / 실행 로그
#   POST http://127.0.0.1:9991/api/agent   {prompt}
#   GET  http://127.0.0.1:9991/api/gitlog
#==================================================================================
@app.route("/api/agent", methods=["POST"])
def api_agent():
    v_prompt = ((request.get_json(silent=True) or {}).get("prompt") or "").strip()
    if not v_prompt:
        return jsonify({"ok": False, "msg": "요청 내용을 입력하세요."}), 400
    with LOCK:
        try:
            ans, logs = MY_AGENT_LOOP(v_prompt)
        except Exception as e:
            return jsonify({"ok": False, "msg": f"에이전트 실행 실패 : {e}"}), 500
    return jsonify({"ok": True, "answer": ans, "logs": logs})

@app.route("/api/gitlog")
def api_gitlog():
    return jsonify({"logs": list(reversed(GIT_LOG))[:200]})

@app.route("/api/gitlog/clear", methods=["POST"])
def api_gitlog_clear():
    GIT_LOG.clear()
    MY_SAVE_JSON(LOG_JSON, GIT_LOG)
    return jsonify({"ok": True})


#==================================================================================
# API : ⚙️ 설정 (경로 / 원격 주소 / 사용자 이름 / 저장소 준비 / 안전 설정)
#   GET  http://127.0.0.1:9991/api/settings
#==================================================================================
URL_CRED_RE = re.compile(r"^(https?://)[^/@\s]+@", re.I)         # https://아이디:토큰@ 부분

def MY_CLEAN_URL(url):
    """원격 주소에서 아이디·토큰 제거 (토큰은 .env 의 GITHUB_TOKEN 으로 자동 전달)"""
    return URL_CRED_RE.sub(r"\1", (url or "").strip())

def MY_CHECK_DIR(v, name):
    v = (v or "").strip().strip('"')
    if not v:
        raise ValueError(f"{name} 경로를 입력하세요.")
    p = Path(os.path.expandvars(os.path.expanduser(v)))
    if not p.is_absolute():
        raise ValueError(f"{name} 는 전체 경로로 입력하세요. (예: C:\\project\\workspace)")
    if p.exists() and not p.is_dir():
        raise ValueError(f"{name} 가 폴더가 아닙니다: {p}")
    return p

#---------- GitHub API (읽기 전용 : 토큰 계정 / 저장소 권한 확인) ----------
GH_API   = "https://api.github.com"
GH_RE    = re.compile(r"github\.com[:/]+([^/\s]+)/([^/\s]+?)(?:\.git)?/?$", re.I)
ID_CACHE = {}                                          # 토큰 → 계정 정보 (.env 다시 읽기 때 비움)

def MY_GH_GET(path):
    req = urllib.request.Request(GH_API + path, headers={
          "Authorization": f"Bearer {MY_TOKEN}"
        , "Accept": "application/vnd.github+json"
        , "User-Agent": "git-agent"})
    try:
        with urllib.request.urlopen(req, timeout=8) as r:
            return r.status, json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return e.code, {}
    except Exception as e:
        return 0, {"error": str(e)}

def MY_GH_ACCOUNT():
    """토큰 주인의 GitHub 계정 {login, name, id} (토큰 없으면 None, 실패하면 {error})"""
    if not MY_TOKEN:
        return None
    if MY_TOKEN not in ID_CACHE:
        st, j = MY_GH_GET("/user")
        ID_CACHE[MY_TOKEN] = {"login": j["login"], "name": j.get("name") or "", "id": j["id"]} if st == 200 and "login" in j else {"error": st}
    return ID_CACHE[MY_TOKEN]

def MY_ENV(key):
    """.env 파일 값 우선 (서버를 끄지 않고 .env 를 고쳐도 반영), 없으면 환경변수"""
    try:
        v = dotenv_values(ENV_FILE).get(key)
    except Exception:
        v = None
    if v is None and key in OS_ENV_KEYS:          # .env 에서 지운 값은 [다시 읽기] 하면 바로 사라지게
        v = os.getenv(key, "")
    return (v or "").strip()

def MY_RELOAD_ENV():
    """.env 다시 읽기 : 토큰이 바뀌었으면 git 인증도 교체"""
    global MY_TOKEN
    MY_TOKEN = MY_ENV("GITHUB_TOKEN")
    MY_SET_TOKEN_ENV()
    ID_CACHE.clear()

#---------- 커밋 작성자 : .env → GitHub 토큰 계정 → (없으면) 기존 git config ----------
#   이름   : GIT_USER_NAME  > GitHub 프로필 이름 > GitHub 아이디
#   이메일 : GIT_USER_EMAIL > GitHub noreply 주소 (아이디+번호@users.noreply.github.com : 항상 내 프로필에 연결)
#   웹 화면에서는 바꿀 수 없음 (남의 이름으로 커밋하는 것 방지)
def MY_IDENTITY():
    acc   = MY_GH_ACCOUNT() or {}
    login = acc.get("login", "")
    name, email = MY_ENV("GIT_USER_NAME"), MY_ENV("GIT_USER_EMAIL")
    name_src  = ".env" if name else ""
    email_src = ".env" if email else ""
    if not name and login:
        name, name_src = acc["name"] or login, "GitHub 계정"
    if not email and login:
        email, email_src = f"{acc['id']}+{login}@users.noreply.github.com", "GitHub noreply"
    warn = []
    if MY_TOKEN and not login:
        warn.append("토큰으로 GitHub 계정을 확인하지 못했습니다 (토큰 만료·오타, 인터넷 연결 확인)")
    if not MY_TOKEN:
        warn.append(".env 에 GITHUB_TOKEN 이 없습니다 (GitHub 에 push 불가)")
    return {"name": name, "email": email, "name_src": name_src, "email_src": email_src, "login": login, "warn": warn}

#---------- 원격(GitHub) 쓰기 권한 확인 ----------
def MY_GH_PERM(url=None):
    url = url if url is not None else MY_GIT(["remote", "get-url", "origin"], verbose=False)["out"]
    m = GH_RE.search(MY_CLEAN_URL(url))
    if not m:
        return {"github": False, "msg": "연습용 원격(GitHub 아님) : 권한 확인 생략"}
    owner, repo = m.group(1), m.group(2)
    if not MY_TOKEN:
        return {"github": True, "push": False, "msg": "✘ .env 에 GITHUB_TOKEN 이 없어 push 할 수 없습니다"}
    acc = MY_GH_ACCOUNT() or {}
    who = f" · 계정 {acc['login']}" if acc.get("login") else ""
    st, j = MY_GH_GET(f"/repos/{owner}/{repo}")
    if st == 200:
        if (j.get("permissions") or {}).get("push"):
            return {"github": True, "push": True, "msg": f"✔ 쓰기 가능{who}"}
        return {"github": True, "push": False, "msg": f"✘ 읽기만 가능{who} → 저장소 주인에게 협업자 초대를 요청하고, 받은 초대를 수락하세요"}
    if st in (401,):
        return {"github": True, "push": False, "msg": "✘ 토큰이 만료되었거나 잘못되었습니다 (.env 의 GITHUB_TOKEN 확인)"}
    if st in (403, 404):
        return {"github": True, "push": False, "msg": f"✘ 저장소를 볼 수 없습니다{who} (주소 오타, 또는 비공개 저장소라 협업자 초대·수락이 필요)"}
    return {"github": True, "push": None, "msg": f"권한 확인 실패 (GitHub 응답 {st or '없음'})"}


def MY_SAVE_SETTINGS():
    if not os.getenv("GIT_AGENT_DIR") or os.getenv("GIT_AGENT_SETTINGS"):
        MY_SAVE_JSON(SETTINGS_JSON, SETTINGS)

def MY_SETTINGS_VIEW():
    is_repo = (LOCAL_DIR / ".git").exists()
    git_cfg = lambda k: MY_GIT(["config", "--get", k], verbose=False)["out"].strip() if is_repo else ""
    return {
          "ws_dir"           : str(WS_DIR)
        , "local_dir"        : str(LOCAL_DIR)
        , "ws_exists"        : WS_DIR.is_dir()
        , "local_exists"     : LOCAL_DIR.is_dir()
        , "local_empty"      : LOCAL_DIR.is_dir() and not any(LOCAL_DIR.iterdir())
        , "local_is_repo"    : is_repo
        , "remote_url"       : MY_MASK(MY_CLEAN_URL(MY_GIT(["remote", "get-url", "origin"], verbose=False)["out"])) if is_repo else ""
        , "user_name"        : git_cfg("user.name")                    # 실제 커밋에 쓰이는 값 (local_repo git config)
        , "user_email"       : git_cfg("user.email")
        , "identity"         : MY_IDENTITY()                           # 어디서 왔는지 (.env / GitHub 계정)
        , "allow_mate_github": bool(SETTINGS.get("allow_mate_github"))
        , "token_set"        : bool(MY_TOKEN)
        , "ready"            : MY_READY()
        , "gitignore"        : (WS_DIR / ".gitignore").exists() or (LOCAL_DIR / ".gitignore").exists()
    }

def MY_APPLY_USER():
    """.env / GitHub 토큰 계정의 이름·이메일을 local_repo 에 적용 (둘 다 없으면 기존 git config 유지)"""
    if not (LOCAL_DIR / ".git").exists():
        return
    idn = MY_IDENTITY()
    cfg = lambda k: MY_GIT(["config", "--get", k], verbose=False)["out"].strip()
    if idn["name"]  and cfg("user.name")  != idn["name"]:  MY_GIT(["config", "user.name",  idn["name"]])
    if idn["email"] and cfg("user.email") != idn["email"]: MY_GIT(["config", "user.email", idn["email"]])

def MY_SET_ORIGIN(url):
    if MY_GIT(["remote", "get-url", "origin"], verbose=False)["ok"]:
        return MY_GIT(["remote", "set-url", "origin", url])
    return MY_GIT(["remote", "add", "origin", url])

@app.route("/api/settings")
def api_settings():
    with LOCK:
        return jsonify({"ok": True, **MY_SETTINGS_VIEW()})

#---------- 1) 경로 지정 ----------
@app.route("/api/settings/paths", methods=["POST"])
def api_settings_paths():
    d = request.get_json(silent=True) or {}
    with LOCK:
        if MY_IS_MERGING():
            return jsonify({"ok": False, "msg": "충돌 해결 중에는 경로를 바꿀 수 없습니다."}), 400
        try:
            ws, local = MY_CHECK_DIR(d.get("ws_dir"), "workspace"), MY_CHECK_DIR(d.get("local_dir"), "local_repo")
        except ValueError as e:
            return jsonify({"ok": False, "msg": str(e)}), 400
        a, b = ws.resolve(), local.resolve()
        if a == b or a.is_relative_to(b) or b.is_relative_to(a):
            return jsonify({"ok": False, "msg": "workspace 와 local_repo 는 서로 다른 폴더여야 하고, 한쪽이 다른 쪽 안에 있으면 안 됩니다."}), 400
        ws.mkdir(parents=True, exist_ok=True)                   # workspace 는 없으면 만듦 (local_repo 는 clone/init 으로 준비)
        SETTINGS.update({"ws_dir": str(ws), "local_dir": str(local)})
        MY_APPLY_PATHS(); MY_SAVE_SETTINGS()
        msg = "경로를 저장했습니다."
        if not (local / ".git").exists():
            msg += " local_repo 가 아직 git 저장소가 아닙니다 → 아래 '저장소 준비' 에서 내려받기(clone) 또는 새로 만들기(init)."
        return jsonify({"ok": True, "msg": msg, **MY_SETTINGS_VIEW()})

#---------- 2) 원격 주소 저장 / 연결 확인 ----------
@app.route("/api/settings/remote", methods=["POST"])
def api_settings_remote():
    url = MY_CLEAN_URL((request.get_json(silent=True) or {}).get("url"))
    with LOCK:
        if not (LOCAL_DIR / ".git").exists():
            return jsonify({"ok": False, "msg": "local_repo 가 git 저장소가 아닙니다. 먼저 저장소를 준비하세요."}), 400
        if not url:
            return jsonify({"ok": False, "msg": "원격 주소를 입력하세요."}), 400
        res = MY_SET_ORIGIN(url)
        if not res["ok"]:
            return jsonify({"ok": False, "msg": res["err"]}), 400
        chk = MY_GIT(["ls-remote", "--heads", "origin"])
        MY_GIT(["fetch", "origin", "--prune"], verbose=False)
        perm = MY_GH_PERM(url)
        msg = "원격 주소를 저장했습니다. " + ("연결 확인 OK" if chk["ok"] else f"연결 실패 : {chk['err'][:200]}") + (" · " + perm["msg"] if perm["github"] else "")
        return jsonify({"ok": True, "connected": chk["ok"], "perm": perm, "msg": msg, **MY_SETTINGS_VIEW()})

@app.route("/api/settings/check", methods=["POST"])
def api_settings_check():
    with LOCK:
        if not (LOCAL_DIR / ".git").exists():
            return jsonify({"ok": False, "msg": "local_repo 가 git 저장소가 아닙니다."}), 400
        chk = MY_GIT(["ls-remote", "--heads", "origin"])
        if not chk["ok"]:
            return jsonify({"ok": False, "msg": f"연결 실패 : {chk['err'][:300]}"})
        heads = [l.split("refs/heads/")[-1] for l in chk["out"].splitlines() if "refs/heads/" in l]
        perm  = MY_GH_PERM()
        msg   = f"연결 OK · 원격 브랜치 {heads or '(비어 있음 : 첫 push 전)'}" + (" · " + perm["msg"] if perm["github"] else "")
        return jsonify({"ok": perm.get("push") is not False, "perm": perm, "msg": msg})

#---------- 3) 저장소 준비 : 내려받기(clone, 두 번째 사람) / 새로 만들기(init, 처음 만드는 사람) ----------
@app.route("/api/settings/clone", methods=["POST"])
def api_settings_clone():
    url = MY_CLEAN_URL((request.get_json(silent=True) or {}).get("url"))
    with LOCK:
        if not url:
            return jsonify({"ok": False, "msg": "내려받을 원격 주소를 입력하세요."}), 400
        if LOCAL_DIR.exists() and any(LOCAL_DIR.iterdir()):
            return jsonify({"ok": False, "msg": f"local_repo 폴더가 비어 있지 않습니다: {LOCAL_DIR}\n빈 폴더나 새 경로를 지정하세요."}), 400
        LOCAL_DIR.parent.mkdir(parents=True, exist_ok=True)
        res = MY_GIT(["clone", url, str(LOCAL_DIR)], cwd=LOCAL_DIR.parent)
        if not res["ok"]:
            return jsonify({"ok": False, "msg": f"내려받기 실패 : {res['err'][:300]}"}), 400
        WS_DIR.mkdir(parents=True, exist_ok=True)
        MY_APPLY_USER()
        return jsonify({"ok": True, "msg": "원격 저장소를 local_repo 로 내려받았습니다(clone). 파일을 workspace 로 꺼내(local → workspace) 작업하세요.", **MY_SETTINGS_VIEW()})

@app.route("/api/settings/init", methods=["POST"])
def api_settings_init():
    url = MY_CLEAN_URL((request.get_json(silent=True) or {}).get("url"))
    with LOCK:
        if (LOCAL_DIR / ".git").exists():
            return jsonify({"ok": False, "msg": "이미 git 저장소입니다."}), 400
        LOCAL_DIR.parent.mkdir(parents=True, exist_ok=True)
        if url:                                                 # 원격에 이미 기록이 있으면 init 대신 clone 해야 함
            chk = MY_GIT(["ls-remote", "--heads", url], cwd=LOCAL_DIR.parent)
            if chk["ok"] and chk["out"].strip():
                return jsonify({"ok": False, "msg": "원격 저장소에 이미 커밋이 있습니다. 새로 만들기(init) 대신 '내려받기(clone)' 를 사용하세요. "
                                                    "(init 후 push 하면 기록이 달라 거절됩니다)"}), 400
        LOCAL_DIR.mkdir(parents=True, exist_ok=True)
        res = MY_GIT(["init", "-b", "main"], cwd=LOCAL_DIR)
        if not res["ok"]:
            return jsonify({"ok": False, "msg": res["err"]}), 400
        if url:
            MY_SET_ORIGIN(url)
        WS_DIR.mkdir(parents=True, exist_ok=True)
        MY_APPLY_USER()
        return jsonify({"ok": True, "msg": "새 로컬 저장소를 만들었습니다(init). workspace 에 파일을 만들고 remote 로 드래그하면 첫 push 가 됩니다.", **MY_SETTINGS_VIEW()})

#---------- 4) 커밋 작성자 : 읽기 전용 (.env 다시 읽고 local_repo 에 적용) ----------
#   이름·이메일은 화면에서 바꾸지 않음 → 각자 PC 의 .env (GIT_USER_NAME / GIT_USER_EMAIL / GITHUB_TOKEN)
@app.route("/api/settings/identity", methods=["POST"])
def api_settings_identity():
    with LOCK:
        MY_RELOAD_ENV()
        MY_APPLY_USER()
        v = MY_SETTINGS_VIEW()
        i = v["identity"]
        if not i["name"] and not v["user_name"]:
            msg = "커밋 작성자를 정할 수 없습니다. .env 에 GITHUB_TOKEN(또는 GIT_USER_NAME / GIT_USER_EMAIL)을 넣으세요."
        else:
            msg = f".env 를 다시 읽었습니다. 커밋 작성자 : {v['user_name'] or i['name']} <{v['user_email'] or i['email']}>"
        return jsonify({"ok": True, "msg": msg, **v})

#---------- 5) 안전 설정 : .gitignore 만들기 / 팀원 시뮬레이션 GitHub 허용 ----------
GITIGNORE_TEXT = """# 3단 Git Agent 기본 제외 목록
*_bak_*
.env
__pycache__/
.ipynb_checkpoints/
*.pyc
.DS_Store
Thumbs.db
"""

@app.route("/api/settings/gitignore", methods=["POST"])
def api_settings_gitignore():
    with LOCK:
        if not WS_DIR.is_dir():
            return jsonify({"ok": False, "msg": "workspace 폴더가 없습니다."}), 400
        p = WS_DIR / ".gitignore"
        if p.exists():
            return jsonify({"ok": False, "msg": "workspace 에 .gitignore 가 이미 있습니다. 3단 보드에서 열어 수정하세요."}), 400
        p.write_text(GITIGNORE_TEXT, encoding="utf-8")
        return jsonify({"ok": True, "msg": "workspace 에 .gitignore 를 만들었습니다. 3단 보드에서 remote 로 드래그해 팀과 공유하세요.", **MY_SETTINGS_VIEW()})

@app.route("/api/settings/safety", methods=["POST"])
def api_settings_safety():
    SETTINGS["allow_mate_github"] = bool((request.get_json(silent=True) or {}).get("allow_mate_github"))
    MY_SAVE_SETTINGS()
    return jsonify({"ok": True, "msg": "팀원 시뮬레이션 : 실제 GitHub 에서도 " + ("허용" if SETTINGS["allow_mate_github"] else "막음 (권장)")})


#==================================================================================
# 에러 → JSON (ajax 요청)
#==================================================================================
@app.errorhandler(413)
def too_large(e):
    return jsonify({"ok": False, "msg": "파일이 너무 큽니다. (최대 20MB)"}), 413


if __name__ == "__main__":
    #------ 127.0.0.1 : 내 PC 에서만 접속 (로그인 기능이 없으므로 같은 네트워크에 열지 않음)
    #       debug 모드는 코드 실행 위험이 있어 기본 끔 (개발할 때만 set FLASK_DEBUG=1)
    #------ 커밋 작성자 : .env / GitHub 토큰 계정 → local_repo git config (GitHub 확인이 느려도 서버는 바로 시작)
    threading.Thread(target=lambda: MY_READY() and MY_APPLY_USER(), daemon=True).start()
    app.run(host="127.0.0.1", port=9991, debug=os.getenv("FLASK_DEBUG") == "1")
