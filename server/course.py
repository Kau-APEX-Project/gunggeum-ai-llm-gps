"""LLM 코스: 관람객 요청 문장 → {answer, language, course} (deploy/API.md 의 POST /api/course)

1. 고르기 (LLM 1번, 추론 없음): 재료 = course-input.json (후보 = 권역 대표 전각 + 지도 자연 지점, 후보 사이 걷기 분)
   + 권역 해설(DB 전각 문서, group 으로 묶음). LLM 은 요청 시간(minutes)과 요청에 맞는 후보 id(enum)만 고름.
2. 넣기·순서·체류 (코드, build): 고른 순서대로 시간 안에 끼워 보고 → 걷기 합이 가장 짧은 순서 → 남는 시간을 체류에 나눔.
   예전에는 LLM 이 추론(effort medium)으로 산수까지 해서 10초 걸렸음 → 2.3초 (리포트_1124, 요청 적합 판정도 이김)
3. 설명 (LLM 1번): 고른 곳의 DB 문서(b-<serial>-*)를 고정으로 넣고 챗봇 답변 규칙(ask.SYSTEM)으로 "코스를 왜 이렇게 짰는지 + 곳마다 볼 것"
   → 카드 링크(ask.answer_in → cards.link, LLM 없음).
출발·도착 = here(폰이 보낸 가장 가까운 곳)의 권역 후보, 없으면 광화문. build 결과는 행렬 합이 제한 시간 × SLACK 이하라 fit 이 빼는 곳이 없음
(fit 은 안전장치로 남김) → 폰 fitCourse 가 실제 길로 다시 계산해도 빼는 곳이 없게 (소개글과 지도가 같게).
실행: 루트에서 .venv/Scripts/python deploy/server/course.py → localhost:8001 (OPENAI_API_KEY·DATABASE_URL 필요). 화면은 루트 sim.bat
"""
import itertools
import json
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from ask import OTHER_NAMES, add_fixed, answer_in, answer_language, foreign_name, llm_json, name_keys, places, reply
from cards import card
from pg import Collection

INPUT = Path(__file__).parent / 'course-input.json'  # servermap 이 바뀌면 build.cmd 가 다시 만듦
SLACK = 0.9  # ponytail: 행렬(후보 사이 분)과 폰의 실제 길 차이를 10% 여유로 흡수. 그래도 폰이 빼면 줄일 것
DOC_CHARS = 600  # 경로 단계: 건물 하나당 해설 앞부분만 (권역 안 소속 건물도 고루 들어가게)
NATURE = ('water', 'wood', 'stream', 'spring')
# 들를 곳이 하나도 안 남았을 때 (LLM 없이). 문서 0개로 LLM 을 부르면 ask.SYSTEM 4번 규칙('자료에 없습니다')과 부딪힘
EMPTY = {'English': 'There is nowhere you can visit and return from within this time from where you are. Please ask again with more time.',
         'ภาษาไทย': 'ภายในเวลานี้ไม่มีจุดที่ไปชมแล้วกลับมาได้ทันจากตำแหน่งปัจจุบัน กรุณาเพิ่มเวลาแล้วขอใหม่อีกครั้ง'}
EMPTY_KO = '이 시간 안에는 지금 위치에서 다녀올 수 있는 곳이 없습니다. 시간을 늘려 다시 요청해 주세요.'

PICK = """너는 경복궁 해설사다. 관람객 요청에 맞는 코스에 넣을 곳을 고른다. 걷기 시간 계산·순서·체류 시간은 코드가 정하므로 하지 않는다.

규칙
1. 관람객 요청에서 시간(minutes)을 읽는다. 시간이 없으면 60분으로 한다. 요청에 적힌 시간 그대로 쓴다 (예: "120분" → 120).
2. 후보(candidates) 중 요청(테마·관심사·동행 등)에 맞는 곳을 더 맞는 것부터 순서대로 picks 에 넣는다. 최대 8곳.
   요청이 자연·역사가 아니어도(예: 왕비, 사진 찍기 좋은 곳, 조용한 곳) <documents> 에 근거해 고른다.
   테마 없이 코스만 원하면 경복궁에서 꼭 볼 곳부터 고른다.
3. 출발 곳(관람객이 지금 있는 곳)도 요청에 맞으면 picks 에 넣는다. 같은 곳을 두 번 넣지 않는다.
4. 시간이 짧아도 고르기만 한다. 시간 안에 들어갈지는 코드가 앞에서부터 넣어 보고 정한다.
5. 조용한 곳·산책·아이와 함께·사진·짧은 시간 요청이면 연못·숲·개울·샘(kind water·wood·stream·spring)도 고른다. 자연 지점은 문서가 없으니 natureNear 로 가까운 권역 문서를 보고 판단한다."""
# 체류(분): 최소로 넣어 보고 남는 시간이 있으면 상한까지. 권역 상한은 소속 건물 수로 (향원정처럼 소속 건물이 없는 권역에 15분이 들어가지 않게)
STAY_MIN = {'gate': 2, 'hall': 4}  # 자연 지점은 1
GATE_MAX, NATURE_MAX = 5, 4
MAX_PICKS = 8  # 순서는 전부 순열로 따짐 (8! = 40320)

# 지시문이 한국어라 언어를 끝에 다시 적음 (없으면 태국어 요청도 한국어로 소개함: 리포트_1117 30건 중 6건)
DESCRIBE = """관람객 요청: {request}
관람객의 요청을 보고 네가 아래 순서로 코스를 짰다. 장소·순서·곳 수는 관람객이 고른 것이 아니다 (괄호 = 넣은 이유, 한국어 참고용).
{stops}

{dropped}
이 코스를 관람객에게 소개하라. 먼저 1~2문장으로 이 요청에 맞춰 코스를 왜 이렇게 짰는지 말하고, 이어서 순서대로 곳마다 무엇을 볼 수 있는지 1~2문장씩 쓴다.
요청을 다 맞추지 못했으면(시간이 모자라 일부만 넣음, 요청한 곳이 코스 후보에 없음, 자료에 없는 조건) 첫 문장에서 그 점을 분명히 밝힌다.
관람객이 말하지 않은 것을 요청했다고 쓰지 않는다. "요청하신 네 곳을 모두 포함했습니다", "요청한 순서대로", "follows the order you requested" 같은 말을 쓰지 않는다.
위 순서에 없는 곳을 들를 곳처럼 쓰지 않는다.
걷는 시간·거리·분은 화면이 실제 길로 다시 계산하므로 쓰지 않는다. 자연 지점(연못·숲 등)은 문서가 없으니 이름만 짧게 언급한다.
소개 글 전체를 {language}로 쓴다. 괄호 안 넣은 이유가 한국어여도 그대로 옮기지 말고 {language}로 쓴다."""


def materials():
    return json.loads(INPUT.read_text(encoding='utf-8'))


def documents(col, cands):
    """권역 해설: DB 전각 문서를 권역(group)별로 — 건물마다 문단을 합쳐 앞부분만"""
    got = col.get(where={'type': 'building'})
    paras = {}  # 건물 이름 → (group, [문단])
    for d, m in zip(got['documents'], got['metadatas']):
        paras.setdefault(m['name'], (m['group'], []))[1].append(re.sub(r'^\[[^\]]*\] ', '', d))  # 앞의 [이름 | 영문 | 태국어] 뺌
    by_group = {}
    for name, (group, ps) in paras.items():
        by_group.setdefault(group, []).append(f"[{name}] {chr(10).join(ps)[:DOC_CHARS]}")
    parts = []
    for c in cands:
        if c['kind'] in NATURE:
            continue
        text = '\n'.join(by_group.get(c['name'], []))
        parts.append(f'<document id="{c["id"]}" name="{c["name"]}">\n{text}\n</document>')
    return '\n'.join(parts)


def schema(ids):
    return {'type': 'object', 'additionalProperties': False, 'required': ['minutes', 'picks'],
            'properties': {'minutes': {'type': 'integer'}, 'picks': {'type': 'array', 'items': {'type': 'string', 'enum': ids}}}}


def total(m, stops, start=None):
    """출발 → stops → 출발 걷기 분(후보 행렬) + 체류 합 (실제 길은 폰 fitCourse 가 계산)"""
    start = start or m['start']
    seq = [start, *[s['id'] for s in stops], start]
    return sum(m['walkMin'][a].get(b, 0) for a, b in zip(seq, seq[1:]) if a != b) + sum(s['stayMin'] for s in stops)


def fit(m, stops, minutes, start=None):
    """짠 순서대로 두고, 행렬 합이 minutes × SLACK 을 넘으면 끝에서부터 뺌 → (남은 곳, 뺀 곳).
    폰이 다시 계산할 때 빼는 곳이 없게 해서 소개글과 지도를 맞춤. build 결과는 넘지 않아서 안전장치"""
    kept, dropped = list(stops), []
    while kept and total(m, kept, start) > minutes * SLACK:
        dropped.insert(0, kept.pop())
    return kept, dropped


PASS_MIN = 0.5  # ponytail: 행렬(분)로만 "길 위" 판정. 경회지→경회루처럼 붙은 곳도 걸림(해는 없음)
NEAR_MIN = 1.0  # 걷기 합이 가장 짧은 순서보다 이만큼 안쪽이면 지나친 곳이 적은 순서를 고름 (근정전 지나쳐 사정전 먼저: 12.9 vs 13.0분)


def passed(m, start, stops):
    """(앞 구간 A→B 길 위에 있었는데(A→k→B 가 PASS_MIN 분 안쪽으로 안 늘어남) 그 뒤에야 들르는 곳 수, 곳마다 도착 걷기 분 합)"""
    w = lambda a, b: 0 if a == b else m['walkMin'][a].get(b, 0)
    seq = [start, *[s['id'] for s in stops]]
    walks = [w(a, b) for a, b in zip(seq, seq[1:])]
    late = sum(any(w(seq[i], k) + w(k, seq[i + 1]) <= w(seq[i], seq[i + 1]) + PASS_MIN for i in range(p - 1))
               for p, k in enumerate(seq) if p >= 2)
    return late, round(sum(itertools.accumulate(walks)), 6)  # 그래도 같으면 도착 걷기 분 합이 작은 쪽 = 가는 길에 먼저 들름


def stay_max(c):
    return {'gate': GATE_MAX, 'hall': min(15, 6 + len(c.get('members') or []))}.get(c['kind'], NATURE_MAX)


def build(m, picks, minutes, start):
    """LLM 이 고른 곳(picks, 맞는 것부터) → 코스 stops [{id, stayMin, why}]. 결과는 항상 total ≤ minutes × SLACK, 중복·0분 없음.
    1. 넣기: picks 순서대로 최소 체류로 가장 짧아지는 자리에 끼워 보고, 시간 안일 때만 넣음
    2. 순서: 넣은 곳을 전부 순열로 따져 걷기 합이 가장 짧은 순서. 출발 곳은 맨 앞. 합이 가장 짧은 것보다 NEAR_MIN 분 안쪽
       (시간 안인 것만)이면 지나친 곳을 나중에 들르는 수(passed)가 적은 쪽(FE 점검: 근정전 지나쳐 올라갔다 마지막에 들름),
       그다음 걷기 합이 짧은 쪽, 도착 걷기 분 합이 작은 쪽(가는 길에 먼저 들름),
       그래도 같으면 원을 도는 두 방향 중 출발에서 첫 곳이 가까운 쪽
    3. 체류: 남는 시간을 1분씩, 상한 대비 덜 찬 곳부터"""
    cand = {c['id']: c for c in m['candidates']}
    limit = minutes * SLACK
    stops = []
    for sid in dict.fromkeys(picks):  # 중복 제거, 순서 유지
        if len(stops) >= MAX_PICKS:
            break
        s = {'id': sid, 'stayMin': STAY_MIN.get(cand[sid]['kind'], 1), 'why': ''}
        best = min((stops[:i] + [s] + stops[i:] for i in range(len(stops) + 1)), key=lambda x: total(m, x, start))
        if total(m, best, start) <= limit:
            stops = best
    if stops:
        home = [s for s in stops if s['id'] == start]  # 출발 곳은 걷기 0분이라 어디 둬도 합이 같음 → 맨 앞
        rest = [s for s in stops if s['id'] != start]
        w = m['walkMin'][start]
        orders = [(round(total(m, home + list(x), start), 6), home + list(x)) for x in itertools.permutations(rest)]
        best = min(t for t, _ in orders)
        near = [(t, x) for t, x in orders if t == best or (t <= best + NEAR_MIN and t <= limit)]  # 늘어도 시간 안 (폰이 빼지 않게)

        def rank(tx):  # 지나친 곳 수 → 걷기 합 → 도착 걷기 분 합 → 출발에서 첫 곳
            late, arrive = passed(m, start, tx[1])
            return late, tx[0], arrive, w.get(tx[1][len(home)]['id'], 0) if len(tx[1]) > len(home) else 0
        stops = min(near, key=rank)[1]
    while True:
        room = [s for s in stops if s['stayMin'] < stay_max(cand[s['id']])]
        if not room or total(m, stops, start) + 1 > limit:
            break
        min(room, key=lambda s: s['stayMin'] / stay_max(cand[s['id']]))['stayMin'] += 1
    return stops


class Planner:
    """재료(후보·걷기 시간표·해설)와 DB 를 한 번 열어 두고 요청마다 LLM 두 번 (경로 → 설명)"""

    def __init__(self, col):
        self.col = col
        self.m = materials()
        self.cands = self.m['candidates']
        self.ids = [x['id'] for x in self.cands]
        self.name = {x['id']: x['name'] for x in self.cands}
        self.base = (f'<documents>\n{documents(col, self.cands)}\n</documents>\n\n<data>\n'
                     + json.dumps({k: self.m[k] for k in ('start', 'candidates', 'walkMin')}, ensure_ascii=False)
                     + '\n</data>\n\n')

    def start_of(self, here):
        """here(지금 있는 곳 POI id) → 그 곳이 속한 권역의 후보 id. 모르면 광화문 (pois 71곳 모두 group 이 후보 이름)"""
        group = places(self.col).get(here if isinstance(here, str) else '', {}).get('group')
        return next((i for i in self.ids if self.name[i] == group), self.m['start'])

    def route(self, request, start=None):
        """1·2단계: 요청 문장 → LLM 고르기 {minutes, picks} → build → {minutes, stops:[{id, stayMin, why}]}. 시간이 없으면 60분. start = 출발·도착 후보 id"""
        start = start or self.m['start']
        # 출발은 요청 옆에만 (self.base 는 요청마다 같아서 프롬프트 캐시가 됨)
        c = llm_json(PICK, self.base + f'출발: {self.name[start]} ({start})\n관람객 요청: {request}\n이 요청에 맞는 곳을 골라라.',
                     300, schema=schema(self.ids), effort='none')
        stops = build(self.m, c['picks'], c['minutes'], start)
        print(f'[{request}] {self.name[start]} 출발 {c["minutes"]}분: 고름 {[self.name[i] for i in c["picks"]]} → '
              + ' → '.join(f"{self.name[s['id']]} {s['stayMin']}" for s in stops) + f' (행렬 {total(self.m, stops, start):.0f}분)', flush=True)
        return {'minutes': c['minutes'], 'stops': stops}

    def describe(self, request, stops, language, dropped=()):
        """2단계: 고른 곳의 DB 문서를 고정으로 넣고 챗봇 규칙으로 코스 소개 → 카드 링크 붙은 답변"""
        fixed = {}
        for s in stops:  # 자연 지점(nature:)은 DB 문서가 없어 안 들어감
            add_fixed(self.col, {'type': 'building', 'nameId': s['id']}, fixed)
        # ponytail: 대표 전각 문서만 (권역 소속 건물 전부 넣으면 수만 자). 소속 건물 얘기가 빠지면 group 으로 넓힐 것
        lines = '\n'.join(f"{i}. {self.shown(s['id'], language)}{' (자연 지점)' if s['id'].startswith('nature:') else ''} ({self.names_in(s['why'], language)})"
                          for i, s in enumerate(stops, 1))
        cut = f"시간이 모자라 뺀 곳: {', '.join(self.shown(s['id'], language) for s in dropped)}" if dropped else ''
        text, _ = answer_in(self.col, list(fixed.values()), DESCRIBE.format(request=request, stops=lines, dropped=cut, language=language), language,
                            self.col.get(ids=list(fixed))['metadatas'])
        return text

    def shown(self, sid, language):
        """소개 지시문의 곳 이름: 외국어면 'คอนชองกุง (건청궁)' 처럼 그 언어 이름 + 괄호 한글 (한글만 주면 그대로 옮겨 씀, #6)"""
        ko = self.name[sid]
        full = language != '한국어' and foreign_name(self.col, ko, language, sid)
        return f"{full.split(' (')[0]} ({ko})" if full else ko

    def names_in(self, text, language):
        """넣은 이유(why) 안 한글 이름 → 그 언어 이름. 태국어 요청이어도 경로 LLM 이 'มี 만춘전 กับ 천추전' 처럼 한글 이름을 섞어 쓰고,
        소개 LLM 이 그걸 그대로 옮김 (리포트_1118 3차 K06_th)"""
        if language == '한국어':
            return text
        kos = sorted({m['name'] for m in places(self.col).values()} | set(OTHER_NAMES), key=len, reverse=True)  # 근정전 조정 먼저
        return re.sub('|'.join(map(re.escape, kos)), lambda x: (foreign_name(self.col, x[0], language) or x[0]).split(' (')[0], text)

    def make(self, request, language=None, here=None):
        """POST /api/course 응답: {answer, language, course: {minutes, start, stops: [{id, stayMin}]}}.
        language 없으면 요청 문장으로 정함. here = 가장 가까운 곳 POI id → 그 권역에서 출발·도착 (없으면 광화문)"""
        start = self.start_of(here)
        c = self.route(request, start)
        stops, dropped = fit(self.m, c['stops'], c['minutes'], start)
        if dropped:
            print(f'  시간 맞춤: {", ".join(self.name[s["id"]] for s in dropped)} 뺌', flush=True)
        language = language or answer_language(request)
        answer = self.describe(request, stops, language, dropped) if stops else EMPTY.get(language, EMPTY_KO)  # 0곳이면 고정 문장
        return {'answer': answer, 'language': language,
                'course': {'minutes': c['minutes'], 'start': start, 'stops': [{'id': s['id'], 'stayMin': s['stayMin']} for s in stops]}}


def serve(port=8001):
    """deploy/API.md 의 4개(/api/ask·/api/course·/api/card·/api/health)를 띄우는 확인용 임시 서버 (sim.html 의 코스·질문 칸이 부름).
    정식 API 서버는 아직 없음. 화면(정적 파일)은 sim.bat 의 http-server 가 띄움 — 지도 타일(pmtiles)이 Range 요청을 써서 파이썬 기본 서버로는 안 됨"""
    col = Collection()
    p, names = Planner(col), name_keys(col)
    # 형식 검사(history 항목·here·nearest 문자열)는 ask.reply·Planner 안에서 함 → 여기와 BE 는 본문 값을 그대로 넘김
    routes = {'/api/course': ('request', lambda s, body: p.make(s, here=body.get('nearest') or body.get('here'))),
              '/api/ask': ('question', lambda s, body: reply(col, names, s, body.get('history'), body.get('here'), p, body.get('nearest'))[0])}

    class Handler(BaseHTTPRequestHandler):
        def cors(self, code, body=None):
            self.send_response(code)
            self.send_header('Access-Control-Allow-Origin', '*')  # localhost:8080 의 sim.html 에서 부름
            self.send_header('Access-Control-Allow-Headers', 'Content-Type')
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.end_headers()
            if body is not None:
                self.wfile.write(json.dumps(body, ensure_ascii=False).encode())

        def do_OPTIONS(self):
            self.cors(204)

        def do_GET(self):
            url = urlparse(self.path)
            if url.path == '/api/health':
                return self.cors(200, {'ok': True})
            if url.path == '/api/card':
                cid = parse_qs(url.query).get('id', [''])[0]
                if not cid:
                    return self.cors(400, {'error': '쿼리에 id 필요'})
                c = card(col, cid)
                return self.cors(200, c) if c else self.cors(404, {'error': '없는 카드'})
            self.send_response(200)  # 브라우저로 이 주소를 열었을 때 안내
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.end_headers()
            self.wfile.write('<meta charset="utf-8"><p>코스·질문 API 가 켜져 있음 (화면 아님).</p><p>화면: sim.bat 실행 → '
                             '<a href="http://localhost:8080/deploy/visit/sim.html">http://localhost:8080/deploy/visit/sim.html</a>'
                             ' 의 코스·질문 칸</p>'.encode())

        def do_POST(self):
            if self.path not in routes:
                return self.cors(404, {'error': '없는 경로'})
            field, run = routes[self.path]
            try:
                body = json.loads(self.rfile.read(int(self.headers.get('Content-Length') or 0)))
                text = body[field].strip()[:300]
                assert text
            except Exception:
                return self.cors(400, {'error': f'JSON 본문에 {field} (빈 문자열 아님) 필요'})
            try:
                self.cors(200, run(text, body))
            except Exception as e:  # LLM·DB 실패는 화면 로그에 보이게
                self.cors(500, {'error': str(e)})

        def log_message(self, *a):
            pass

    print(f'API http://localhost:{port}/api/ (ask·course·card·health) — 화면은 sim.bat (끝내려면 Ctrl+C)', flush=True)
    ThreadingHTTPServer(('localhost', port), Handler).serve_forever()


if __name__ == '__main__':
    serve()
