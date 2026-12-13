"""맥락 반영 확인 (키·DB 없이): python server/test_context.py
- 지금 위치(here) 규칙은 LLM 을 부르지 않음
- 후속 질문은 intent 호출이 같이 다시 씀 → 가짜 LLM 으로 배관만 확인 (history 가 들어가는지, 다시 쓴 질문이 검색에 쓰이는지, 답변 언어는 원문 기준인지)"""
import json
import os

os.environ.setdefault('OPENAI_API_KEY', 'test')
import ask  # noqa: E402

GYO = {'type': 'building', 'serial': 164, 'name': '교태전', 'name_en': 'Gyotaejeon (Queen’s Bedchamber)',
       'name_th': 'คโยแทจอน (พระตำหนักบรรทมราชินี)', 'nameId': 'place:gyotaejeon'}
GEUN = {'type': 'building', 'serial': 160, 'name': '근정전', 'name_en': 'Geunjeongjeon (Throne Hall)', 'nameId': 'place:geunjeongjeon-hall'}


class Col:  # pg.Collection 흉내: type 만 주면 전각 전부 = places
    name = 'test'

    def get(self, where=None, ids=None):
        return {'metadatas': [GYO, GEUN] if where == {'type': 'building'} else []}


names = {'교태전': ['교태전', 'gyotaejeon', 'คโยแทจอน'], '근정전': ['근정전', 'geunjeongjeon']}
ask.SHOW_STAGES = False
ask.llm = lambda *a, **k: (_ for _ in ()).throw(AssertionError('LLM 을 부르면 안 됨'))
col = Col()
G = 'place:geunjeongjeon-hall'  # 지금 있는 곳 (폰이 보낸 here)
assert ask.prepare(col, names, '현재 내 위치를 설명해줘', G) == '현재 내 위치를 설명해줘 (근정전)'
assert ask.prepare(col, names, '지금위치 설명해', G) == '지금위치 설명해 (근정전)'
assert ask.prepare(col, names, 'Where am I?', G) == 'Where am I? (Geunjeongjeon)'
assert ask.prepare(col, names, '거기는 누가 살았어?', G) == '거기는 누가 살았어?'  # 거기 = 앞 대화 (intent 가 처리)
assert ask.prepare(col, names, '여기가 교태전이야?', G) == '여기가 교태전이야?'  # 이름을 물으면 위치 안 붙임
assert ask.prepare(col, names, '현재 내 위치를 설명해줘', 'place:none') == '현재 내 위치를 설명해줘'  # 모르는 id
assert ask.prepare(col, names, '현재 내 위치를 설명해줘') == '현재 내 위치를 설명해줘'  # here 없음

# 후속 질문: intent 한 번에 kind + standalone. 가짜 LLM 이 받은 입력을 기록
seen = []


def fake(system, user, max_tokens, schema=None, effort=None):
    seen.append(user)
    if schema:  # intent
        return json.dumps({'kind': 'question', 'to': None, 'amenity': None,
                           'standalone': 'Who lived in Gyotaejeon?' if '<history>' in user else 'IGNORED'})
    return '답변'


ask.llm = fake
h = [{'question': 'What is Gyotaejeon?', 'answer': '[Gyotaejeon](card:b-164) is the queen’s quarters.'}]
it = ask.intent(col, 'Who lived there?', h)
assert it['standalone'] == 'Who lived in Gyotaejeon?'
assert '<history>' in seen[-1] and 'card:' not in seen[-1] and 'Gyotaejeon is the queen' in seen[-1]  # 카드 링크는 지우고 넣음
assert ask.intent(col, '근정전이 뭐야?')['standalone'] == '근정전이 뭐야?'  # 앞 대화 없으면 원문 그대로 (LLM 이 바꿔도)
assert '<history>' not in seen[-1]

got = {}
ask.retrieve = lambda col, names, q, s, korean=None: (got.setdefault('q', q), s.update(fixed=[], picked=[]), [])[2]
ask.link = lambda text, *a: text
ask.glosses = lambda col: None
r, _ = ask.reply(col, names, 'Who lived there?', h)
assert got['q'] == 'Who lived in Gyotaejeon?' and r['language'] == 'English'  # 검색은 다시 쓴 질문, 언어는 원문

# 코스 시간 맞춤(course.fit)·출발 권역(start_of): LLM·DB 없이
import course  # noqa: E402

M = {'start': 'A', 'walkMin': {'A': {'B': 5, 'C': 10}, 'B': {'A': 5, 'C': 5}, 'C': {'A': 10, 'B': 5}}}
S = [{'id': 'B', 'stayMin': 10}, {'id': 'C', 'stayMin': 10}]  # A→B→C→A = 5+5+10 + 20 = 40분
assert course.total(M, S) == 40 and course.fit(M, S, 45) == (S, [])  # 45 × 0.9 = 40.5 안
assert course.fit(M, S, 40) == (S[:1], S[1:])  # 36 밖 → 끝(C)부터 뺌 → A→B→A 20분
assert course.total(M, S[:1], 'C') == 5 + 5 + 10  # 출발 C: C→B→C
p = object.__new__(course.Planner)
p.col, p.m = col, {'start': 'place:gwanghwamun-gate'}
p.name = {'place:gwanghwamun-gate': '광화문', 'place:gyotaejeon': '교태전'}
p.ids = list(p.name)
GYO['group'] = '교태전'
assert p.start_of('place:gyotaejeon') == 'place:gyotaejeon'  # here 의 권역 = 후보
assert p.start_of('place:none') == p.start_of(None) == p.start_of(['x']) == 'place:gwanghwamun-gate'  # 모르면·형식 틀리면 광화문

# 들를 곳이 0곳이면 설명 LLM 을 안 부르고 고정 문장
p.route = lambda request, start: {'minutes': 5, 'stops': [{'id': 'B', 'stayMin': 10, 'why': ''}]}
p.m = {**M, 'start': 'A'}
p.name, p.ids = {'A': '가', 'B': '나'}, ['A', 'B']
p.describe = lambda *a: (_ for _ in ()).throw(AssertionError('0곳이면 describe 를 부르면 안 됨'))
r = p.make('5분 코스')
assert r['course'] == {'minutes': 5, 'start': 'A', 'stops': []} and r['answer'] == course.EMPTY_KO
assert p.make('5 minute tour')['answer'] == course.EMPTY['English']

# 모델이 JSON 을 두 번 이어 붙여 줘도 첫 객체만 읽음
ask.llm = lambda *a, **k: '{"kind": "question"}\n{"kind": "question"}'
assert ask.llm_json('s', 'u', 10) == {'kind': 'question'}

# 요청 본문 검사: 형식 틀린 history 항목은 버림, 최근 3개
assert ask.clean_history('x') == ask.clean_history(None) == []
assert ask.clean_history([{'question': 'a' * 400, 'answer': 'b'}, {'question': 1, 'answer': 'b'}, 'x', {'question': 'q'}]) \
    == [{'question': 'a' * 300, 'answer': 'b'}]
assert len(ask.clean_history([{'question': 'q', 'answer': 'a'}] * 5)) == 3

# 코스 요청: planner 가 있으면 코스 action (출발 = nearest, 없으면 here), 없으면 일반 질문
ask.llm = lambda system, user, max_tokens, schema=None, effort=None: json.dumps(
    {'kind': 'course', 'to': None, 'amenity': None, 'standalone': 'x'}) if schema else '답변'


class FakePlanner:
    def make(self, request, language=None, here=None):
        return {'answer': '코스 소개', 'language': language, 'course': {'minutes': 40, 'start': here, 'stops': []}}


r, _ = ask.reply(col, names, '왕비 위주로 40분 코스 짜줘', here='H', planner=FakePlanner(), nearest='N')
assert r['action'] == {'type': 'course', 'course': {'minutes': 40, 'start': 'N', 'stops': []}} and r['language'] == '한국어'
assert ask.reply(col, names, '코스 짜줘', here='H', planner=FakePlanner())[0]['action']['course']['start'] == 'H'  # nearest 없으면 here
assert ask.reply(col, names, '코스 짜줘', history='bad', here=['x'], planner=FakePlanner())[0]['action']['course']['start'] is None
assert ask.reply(col, names, '왕비 위주로 40분 코스 짜줘')[0]['action'] is None  # planner 없으면 일반 질문

# 외국어 답변: 본문에 이름만 나온 건물은 머리 줄(공식 영문·태국어)을 붙임, 머리가 이미 있으면 안 붙임
assert ask.name_rows(col, '[근정전 | Geunjeongjeon] 뒤쪽에 교태전이 있다') == [
    '[교태전 | Gyotaejeon (Queen’s Bedchamber) | คโยแทจอน (พระตำหนักบรรทมราชินี)]']
assert ask.name_rows(col, '[교태전 | Gyotaejeon] 교태전은') == []
assert ask.name_rows(col, '답도: 계단 가운데 돌\n관련 전각: 164 교태전') == []  # 용어집 끝 목록은 본문 아님
assert ask.name_rows(col, '', '1. ฮยังวอนจี (향원지)') == ['[향원지 | Hyangwonji (Pond) | ฮยังวอนจี (สระน้ำ)]']  # 코스 지시문의 자연 지점
assert ask.foreign_name(col, '교태전', 'ภาษาไทย') == 'คโยแทจอน (พระตำหนักบรรทมราชินี)'
assert ask.foreign_name(col, '녹산', 'English') == 'Noksan (Wooded Hill)' and ask.foreign_name(col, '없는곳', 'English') is None
sent = []
ask.answer_docs = lambda docs, q, lang: (sent.append(docs), ('답', ''))[1]
ask.answer_in(col, ['교태전'], 'q', 'ภาษาไทย', [{'text_th': 'โอมุน'}, {'text_th': 'โอมุน'}, {'text_en': 'Omun'}])
ask.answer_in(col, ['교태전'], 'q', '한국어', [{'text_th': 'โอมุน'}])
assert len(sent[0]) == 3 and 'คโยแทจอน' in sent[0][1] and sent[0][2].endswith(':\nโอมุน')  # 번역은 그 언어만, 한 번씩
assert sent[1] == ['교태전']  # 한국어는 그대로

assert ask.NOISE.sub('', 'ประทับของพระมเหสี เครดิตฟรี') == 'ประทับของพระมเหสี'  # 태국어 답변 끝 잡음
assert ask.NOISE.sub('', 'ชั้นบนกับชั้นล่าง ทดลองใช้ฟรี') == 'ชั้นบนกับชั้นล่าง'
assert ask.NOISE.sub('', 'ฟรีแลนซ์ เป็นอาคาร') == 'ฟรีแลนซ์ เป็นอาคาร'  # 끝 어절만
# 시간 줄이기 (리포트_1128): 규칙 의도·길 묻기 짐작·코스 build — LLM 없이
assert ask.rule_intent('교태전은 언제 지어졌어?', [], names)['kind'] == 'question'
for q in ('교태전 어떻게 가?', '근정전까지 얼마나 걸려요?', '교태전 지도로 보여줘', 'Show me Gyotaejeon on the map', 'Please guide me to Gyotaejeon',
          'Whereabouts is Gyotaejeon located?', 'คโยแทจอนบนแผนที่', '교태전 근처 화장실', '교태전 포함해서 30분 코스', '여기가 교태전이야?'):
    assert ask.rule_intent(q, [], names) is None, q  # 길·편의시설·코스·지금 위치 낱말
assert ask.rule_intent('처음 왔는데 하루종일 어떻게 돌면 좋아요?', [], names) is None  # DB 이름 없음 → AI
assert ask.rule_intent('교태전은 언제 지어졌어?', [{'question': 'q', 'answer': 'a'}], names) is None  # 앞 대화 있음 → AI
GYO_ID = 'place:gyotaejeon'
assert ask.guess_route(col, names, '교태전 어떻게 가?', []) == GYO_ID
assert ask.guess_route(col, names, 'คโยแทจอนอยู่ที่ไหน', []) == GYO_ID
assert ask.guess_route(col, names, '근정전에서 교태전 어떻게 가?', []) is None  # 둘이면 모름
assert ask.guess_route(col, names, '교태전 근처 화장실 어디야?', []) is None  # 편의시설
h2 = [{'question': '강녕전은 누가 썼어?', 'answer': '왕'}, {'question': '그럼 왕비는?', 'answer': '[교태전](card:b-164)에서 지냈습니다'}]
assert ask.guess_route(col, names, '거기 어떻게 가?', h2) == GYO_ID  # 가다류: 최근 턴 답변에서
assert ask.guess_route(col, names, '그건 어디에 있어?', h2) is None  # 어디류: 앞 대화는 안 봄

# 길 묻기: 짐작한 소개를 의도와 동시에 만들고, 같은 (목적지, 언어)는 보관한 소개를 씀
made = []
ask.answer_in = lambda col, docs, q, lang, metas: (made.append(q), ('소개', 'ctx'))[1]
ask.add_fixed = lambda col, where, fixed: fixed.update({'d': 'doc'})
ask.llm = lambda system, user, max_tokens, schema=None, effort=None: json.dumps(
    {'kind': 'route', 'to': GYO_ID, 'amenity': None, 'standalone': '교태전 어떻게 가?'}) if schema else '답변'
ask.ROUTE_CACHE.clear()
r1, _ = ask.reply(col, names, '교태전 어떻게 가?')
r2, _ = ask.reply(col, names, '교태전 가는 길 알려줘')
assert r1 == r2 and r1['action'] == {'type': 'route', 'to': GYO_ID} and len(made) == 1

# 코스 build: 실제 후보·걷기 행렬로 모든 출발 × 여러 시간에서 시간 안·중복 없음·0분 없음·출발 맨 앞
m = course.materials()
ids = [c['id'] for c in m['candidates']]
for start in ids:
    for minutes in (10, 30, 60, 120):
        picks = [start] + ids[::-1][:10]
        b = course.build(m, picks, minutes, start)
        assert course.total(m, b, start) <= minutes * course.SLACK and course.fit(m, b, minutes, start)[1] == []
        assert len({x['id'] for x in b}) == len(b) and all(x['stayMin'] > 0 for x in b)
        assert not any(x['id'] == start for x in b) or b[0]['id'] == start

# 코스 순서: 걷기 합이 같으면 지나가는 길에 들름 (FE 점검 3번: 근정전 지나쳐 갔다 마지막에 돌아옴). picks 순서와 무관하게 같은 결과
rep = ['place:gwanghwamun-gate', 'place:heungnyemun-gate', 'place:gyeonghoeru-pavilion', 'place:gyotaejeon',
       'nature:향원지', 'place:hyangwonjeong', 'place:geunjeongjeon-hall']
want = ['place:gwanghwamun-gate', 'place:heungnyemun-gate', 'place:geunjeongjeon-hall', 'place:gyeonghoeru-pavilion',
        'place:gyotaejeon', 'nature:향원지', 'place:hyangwonjeong']
for picks in (rep, rep[::-1], [rep[i] for i in (6, 2, 5, 0, 3, 1, 4)]):
    assert [x['id'] for x in course.build(m, picks, 60, m['start'])] == want

# 걷기 합이 거의 같아도(사정전 먼저 12.9분 vs 근정전 먼저 13.0분) 근정전을 지나치지 않음 (FE #12 재점검, Ask 30분 코스)
near = ['place:gwanghwamun-gate', 'place:heungnyemun-gate', 'place:seojeongjeon', 'place:geunjeongjeon-hall']
for picks in (near, near[::-1]):
    assert [x['id'] for x in course.build(m, picks, 30, m['start'])] == [near[i] for i in (0, 1, 3, 2)]
print('ok')
