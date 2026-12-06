"""경복궁 해설 챗봇: Postgres(pgvector)에서 검색한 문서로 GPT-6 Luna(OpenAI API)가 답한다.
질문당 LLM 호출: 의도(길·편의시설·코스·질문 + 후속 질문 다시 쓰기) → [질문] 번역(영어·태국어만) → 문서 고르기 → 답변 = 최대 4번,
[길 묻기] 의도 → 답변(목적지 문서 고정) = 2번, [편의시설] 의도 1번, [코스] 의도 → course.Planner 2번 = 3번. 답변 언어: 한국어·English·ภาษาไทย(태국어).
LLM 없이 코드로: 지금 위치 질문에 here 이름 붙이기(prepare), 카드 링크는 이름·DB 풀이·검수 별칭 매칭(cards.link).
시간 줄이기 (reply, 리포트_1123–1128. LLM 호출은 차례로 하나당 약 1.7초라 호출을 빼거나 겹침. 지시문·모델·RAG·API 는 그대로):
  - 규칙 의도(rule_intent): 앞 대화 없는 확실한 일반 질문은 의도 호출 없이 question
  - 의도 판단과 동시에 미리 시작(SPEC): 길 묻기 소개(목적지를 코드로 짐작, guess_route) · 코스(코스 낱말) · 외국어 번역.
    의도 결과와 맞으면 쓰고, 아니면 버리고 지금처럼 (답은 의도 판단이 정한 그대로, 틀리면 버린 호출 비용만 듦)
  - 길 묻기 소개 보관(ROUTE_CACHE): 입력이 (목적지, 언어)로만 정해져 프로세스 메모리에 들고 있음 (DB 문서를 고치면 다시 켤 것)

사용: python deploy/server/ask.py                  대화 모드 (빈 줄 / exit 로 종료)
      python deploy/server/ask.py "강녕전이 뭐야?"   한 번만 묻기  [--debug: 검색된 청크 표시]
      python deploy/server/ask.py "교태전 어떻게 가?"  → 짧은 소개 + [action] {"type": "route", "to": ...}
"""
import json
import math
import os
import re
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

from korean_romanizer.romanizer import Romanizer
from openai import OpenAI

import config  # noqa: F401  deploy/.env 로드 (OPENAI_API_KEY)
from cards import gloss_index, link
from pg import Collection

THAI = re.compile('[฀-๿]')  # 태국 문자

SHOW_STAGES = True # True면 질문마다 0~3단계에서 뽑은 문서를 터미널에 바로 보여줌

# timeout: 가장 긴 호출(코스 소개)이 3~8초. 없으면 기본 600초라 Nginx 504 뒤에도 LLM 을 계속 부름
luna = OpenAI(api_key=os.environ['OPENAI_API_KEY'], timeout=30, max_retries=2)  # deploy/.env (config.py가 로드)
usage = Counter()  # 호출별 토큰 합계 (eval이 비용 계산에 씀)


def llm(system, user, max_tokens, schema=None, effort=None):
    """텍스트 입력 → 텍스트 출력. GPT-6 Luna (추론 effort 또는 LUNA_EFFORT, 기본 none).
    schema(JSON Schema)를 주면 그 모양의 JSON 문자열로만 답함 (course.py)"""
    t = time.time()
    fmt = {'text': {'format': {'type': 'json_schema', 'name': 'out', 'schema': schema, 'strict': True}}} if schema else {}
    res = luna.responses.create(model='gpt-6-luna', reasoning={'effort': effort or os.environ.get('LUNA_EFFORT') or 'none'},
                                max_output_tokens=max_tokens + 2000,  # 추론 토큰도 여기 포함
                                instructions=system, input=user, **fmt)
    usage.update(calls=1, input=res.usage.input_tokens, output=res.usage.output_tokens, seconds=time.time() - t)
    return res.output_text


def llm_json(*args, **kwargs):
    """llm(schema=...) 의 답 → dict. 모델이 같은 JSON 을 두 번 이어 붙여 줄 때가 있어 (json.loads 는 'Extra data' 오류) 첫 객체만 읽음"""
    return json.JSONDecoder().raw_decode(llm(*args, **kwargs).strip())[0]


# 해설사처럼 덧붙여 설명하게 함 (좁은 질문도 1~2문장으로 끝내지 않음). 용어 표기는 나중에 용어집 링크로 씀
SYSTEM = """너는 경복궁 해설사다. 관람객에게 궁궐의 건물과 문화유산을 설명한다.

<documents>
{context}
</documents>

<answer_language>{language}</answer_language>

관람객의 질문에 답할 때 아래 규칙을 따른다.

1. 언어
- 답변 전체를 {language}로 쓴다. 질문이나 문서가 다른 언어여도 마찬가지다.
- {language}가 English나 ภาษาไทย(태국어)이면 문서의 사실을 그 언어로 자연스럽게 옮긴다. 한국어 문장을 번역하지 않고 남겨 두지 않는다. 한국어는 6번 규칙의 괄호 안에만 쓸 수 있다.
- 뜻을 정확히 옮긴다. 일어난 일을 바꾸지 않는다. 폐지된 관청은 "abolished"이지 "dismantled"가 아니고, 무쇠는 "iron"이지 "stone"이 아니다.

2. 문서만 사용
- <documents>에 적힌 사실만 쓴다. 외부 지식, 추측, 문서에 없는 날짜·숫자·이름을 더하지 않는다.
- 확실히 아는 사실이라도 더하지 않는다. 문서에 "임진왜란 때 소실"만 있으면 "1592년"이나 "(1592–1598)"을 붙이지 않는다.
- "안내소에 문의하세요", "공식 홈페이지를 확인하세요" 같은 조언을 넣지 않는다.

3. 문서 고르기
- 먼저 질문이 어느 건물이나 대상에 관한 것인지 정한다.
- 그 대상에 관한 문서를 모두 써서 하나의 답으로 합친다.
- 다른 건물이나 관계없는 주제의 문서는 <documents>에 있어도 무시한다. 예: 근정전 질문에는 경회루 문서를 쓰지 않는다.

4. 정보가 없을 때
- 문서가 질문의 일부만 다루면 그 부분만 답하고, 빠진 부분을 한 문장으로 밝힌다.
  - English: "The documents do not cover [missing part]."
  - ภาษาไทย: "เอกสารไม่มีข้อมูลเกี่ยวกับ [빠진 부분]"
  - 한국어: "[빠진 부분]에 대한 내용은 자료에 없습니다."
- 관련 문서가 하나도 없으면 그 한 문장만 답한다.
- 사과, 추측, 정보가 없는 이유 설명을 하지 않는다.

5. 구성과 길이
- 해설사가 관람객에게 설명하듯 답한다. 묻는 것만 답하고 끝내지 않는다.
- 사실 하나를 묻는 좁은 질문: 첫 문장에서 바로 답한다. 이어서 문서에 있는 관련 내용(그 건물의 용도, 관련 건물·인물, 그 일이 일어난 배경)을 2~4문장 덧붙인다. 덧붙일 내용이 문서에 없으면 덧붙이지 않는다.
- 덧붙인 내용에 대해 "The documents do not cover ...", "자료에 없습니다"를 쓰지 않는다. 이 문장은 질문이 물은 것이 문서에 없을 때만 쓴다. 질문에 답했으면 "자세한 내용은 자료에 없다"를 덧붙이지 않는다.
- 질문이 물은 것이 문서에 없으면 4번 규칙의 문장을 글자 그대로 쓴다. "do not provide", "do not identify"처럼 바꾸지 않는다.
- 문서에 없는 연도를 계산해서 쓰지 않는다. 문서에 "1553년 소실, 이듬해 복구"만 있으면 "1554년"이라고 쓰지 않고 "이듬해"라고 쓴다. 질문이 '언제'를 물으면 문서에 있는 가장 최근 일을 먼저 답한다.
- "X에 대해 알려줘", "X가 뭐야?", "What is X?"처럼 대상 하나를 묻는 질문은 넓은 질문이다. 문서에 있는 내용을 빠짐없이 써서 2~4문단으로 답한다.
- 넓은 질문은 정의 → 창건 → 건축 → 연혁 → 복원 순서로 쓴다. 문서에 없는 단계는 건너뛴다.
- 일반 문단으로 쓴다. 제목, 글머리 기호, 번호 목록(1. 2.), 굵게(**)를 쓰지 않는다. 화면이 마크다운을 그리지 않아 기호가 그대로 보인다.
- 인사, 질문 칭찬, 맺음말, 요약을 넣지 않는다.

6. 이름과 용어
- 옛 이름: 문서가 그 시기의 이름을 따로 적었으면 그 시기에는 그 이름을 쓴다. 예: 1426년에는 홍례문(弘禮門)으로 이름 지어졌다. "흥례문이 그때 명명되었다"고 쓰지 않는다.
- 영어 답변:
  - 고유명사는 로마자 뒤에 괄호로 한글을 쓴다. 예: Geunjeongjeon (근정전). 한글은 처음 나올 때만 붙이고, 그 뒤로는 로마자만 쓴다.  - 문서에 공식 영문·로마자 표기가 있으면 그대로 쓴다. 없으면 국어의 로마자 표기법을 따른다. 예: 사신 → Sasin, 답도 → Dapdo. "SaChin", "Tapdao" 같은 표기는 쓰지 않는다.
  - 건축 용어는 문서 괄호 안에 영문 용어가 있으면 그대로 쓴다.
  - 영문 용어가 없으면 글자 그대로 직역하지 않는다. 로마자로 쓰고 쉬운 말로 풀어 쓴다. 예: "dapdo (답도), a carved stone slab set in the center of the stairway."
  - 한 글자씩 직역하지 않는다. 예: 팔작지붕은 "octagonal roof"가 아니다.
- 태국어 답변:
  - 고유명사는 태국 문자 음역 뒤에 괄호로 한글을 쓴다. 예: คึนจองจอน (근정전). 한글은 처음 나올 때만 붙이고, 그 뒤로는 태국 문자만 쓴다.
  - 건물·용어 문서 머리의 태국어 명칭(태국 문자)을 그대로 쓴다. 없으면 한국어 발음을 태국 문자로 옮긴다(영어 철자를 옮기지 않는다).
  - 그 밖의 규칙은 영어 답변과 같다(직역 금지, 쉬운 말 풀이).
- 한국어 답변:
  - 이름과 용어는 문서에 적힌 그대로 쓴다.
  - 괄호는 문서에 있는 그 단어의 한자를 붙일 때만 쓴다. 예: 집현전(集賢殿). 다른 한글 이름, 추측한 이름, 같은 단어를 괄호에 넣지 않는다. 틀린 예: 수정전(수종전), 답도(답도).

7. 용어집 용어와 고유명사
- 건물·용어·인물 이름은 문서에 적힌 표기를 한 글자도 바꾸지 않고 쓴다.
- 태국어 답변에서는 문서 머리·괄호 안의 태국어 명칭을 한 글자도 바꾸지 않고 쓴다.
- 영어 답변에서는 문서 괄호 안의 공식 영문·로마자 표기를 그대로 쓴다. 예: 답도(踏道, Dapdo ...) → Dapdo. 하이픈, 띄어쓰기, 철자를 바꾸지 않는다. Geoncheonggung을 Geon-cheong-gung이나 Geoncheongung으로 쓰지 않는다.
- 이름을 영어 설명으로만 바꾸지 않는다. 답도를 "stone pathway"라고만 쓰지 않고 "Dapdo, a carved stone pathway"처럼 이름을 함께 쓴다.
- 영어 답변에서 용어집 문서로 받은 용어는 처음 나올 때 반드시 "로마자 (한글), 풀이" 순서로 쓴다. 예: "Seokchuk (석축), stone retaining walls", "Sipjangsaeng (십장생), the ten symbols of longevity". 틀린 예: "stone retaining walls", "symbols of longevity"처럼 풀이만 쓰기.
- 답에 필요한 관련 건물·용어는 "the hall", "the gate", "그 건물"로 뭉뚱그리지 않고 이름으로 쓴다.
- 건물 이름은 문서 머리 [한글 이름 | 영문 명칭 | 태국어 명칭]의 표기를 쓴다. 영어 답변은 영문 명칭의 괄호 앞 로마자, 태국어 답변은 태국어 명칭의 괄호 앞 음역을 쓴다. 예: [흥례문 | Heungnyemun (Palace Gate) | ฮึงนเยมุน (ประตูพระราชวัง)] → Heungnyemun, ฮึงนเยมุน.
- 관직명은 비슷한 서양 직함으로 옮기지 않는다. 판삼사사를 "Vice President"로 쓰지 않고 "Pansamsasa, head of the Three Offices"처럼 로마자와 풀이로 쓴다.
- 용어집 문서 끝의 "관련 전각:" 목록은 그 용어가 나오는 건물 목록일 뿐이다. 이것을 "~와 관련된 제도", "협길당·경성전에 있는 장식"처럼 문장으로 옮기지 않는다.
- 문서에서 무엇이 기록이고 무엇이 잘못 알려진 것인지 바꾸지 않는다. 예: "사자로 잘못 알려졌으나 기록으로 천록임이 확인되었다"를 "옛 기록에 사자로 나온다"로 쓰지 않는다.

답하기 전에 여섯 가지를 확인한다. 모든 문장이 {language}인가? 모든 사실·날짜·이름이 <documents>에 있는가? 모든 이름이 6번 규칙을 따르는가? (영어 답변) 쓴 용어집 용어마다 로마자 이름이 있는가? 괄호가 맞는가? 인사와 조언이 없는가?"""


def key(text):
    return re.sub(r'\s', '', text).lower()


def name_keys(col):
    """{전각·용어 이름: 비교용 키들} — 질문에 이름이 있는지 볼 때 씀.
    키: 한글, 로마자, 영문·태국어 명칭의 괄호 앞(Jiphyeonjeon). 1글자 한글(궐, 칸)·4글자 이하 로마자는 오탐이 많아 뺌"""
    got = col.get(include=['metadatas', 'documents'])
    names = {}
    for d, m in zip(got['documents'], got['metadatas']):
        parts = [re.sub(r'\(.*?\)', '', p).strip() for p in m['name'].split('/')]  # '삼도 / 어도', '사신(四神)'
        keys = names.setdefault(m['name'], [key(parts[0])])
        keys += [key(p) for p in parts if len(p) > 1]
        keys += [key(Romanizer(p).romanize()) for p in parts]
        for col in ('name_en', 'name_th'):  # 'Hyeonpan / Pyeonaek (plaque)' → hyeonpan, pyeonaek
            keys += [key(re.sub(r'\s*\(.*', '', x)) for x in m.get(col, '').split(' / ') if x.strip()]
    return {n: [k for i, k in enumerate(ks) if i == 0 or len(k) >= 5 or re.search('[가-힣]', k) and len(k) > 1]
            for n, ks in names.items()}


def named(names, question):
    q = key(question)
    found = [n for n, keys in names.items() if len(keys[0]) > 1 and any(k in q for k in keys)]
    # '근정전 조정'을 물었으면 '근정전'은, '근정전'을 물었으면 용어 '정전'은 빼기 (더 긴 이름에 포함된 이름 제외)
    return [n for n in found if not any(n != o and names[n][0] in names[o][0] for o in found)]


def to_korean(question):
    """영어 질문 → 한국어 검색어 (벡터 검색용. 답변 언어는 그대로)"""
    return llm('경복궁 안내 질문을 한국어로 번역하라. 궁궐 건물·인물 이름은 한국어 고유명사로 바꿔라 '
               '(Gyotaejeon → 교태전, Empress Myeongseong → 명성황후). 번역문만 출력하라.',
               question, 200).strip()


def bigrams(text):
    t = re.sub(r'[^0-9a-z가-힣]', '', text.lower())
    return [t[i:i + 2] for i in range(len(t) - 1)]


def keyword_index(col, _cache={}):
    if col.name in _cache:
        return _cache[col.name]
    got = col.get(include=['documents', 'metadatas'])
    rows = list(zip(got['ids'], got['documents'], got['metadatas']))
    tfs = [Counter(bigrams(d)) for _, d, _ in rows]
    df = Counter(g for tf in tfs for g in tf)
    _cache[col.name] = rows, tfs, df, sum(sum(tf.values()) for tf in tfs) / len(tfs)
    return _cache[col.name]


def keyword_scores(col, query, k1=1.5, b=0.75):
    """문서마다 BM25 점수 (keyword_index 의 rows 순서)"""
    rows, tfs, df, avg = keyword_index(col)
    q = set(bigrams(query))

    def score(tf):
        size = sum(tf.values())
        return sum(math.log(1 + (len(tfs) - df[g] + 0.5) / (df[g] + 0.5)) * tf[g] * (k1 + 1)
                   / (tf[g] + k1 * (1 - b + b * size / avg)) for g in q if g in tf)
    return [score(tf) for tf in tfs]


def keyword_search(col, query, n):
    """BM25(두 글자 단위). 벡터 검색이 놓치는 글자 그대로의 일치를 잡음
    ('관을 모신 건물' → 태원전 '관을 모시는 빈전'은 벡터 검색 40위 밖)"""
    rows, scores = keyword_index(col)[0], keyword_scores(col, query)
    ranked = sorted(range(len(rows)), key=scores.__getitem__, reverse=True)
    return [rows[i] for i in ranked[:n]]


SELECT = """아래 <documents>는 경복궁 안내 질문에 답하려고 모은 후보 문서다. 문서마다 <doc n="번호">로 감싸 있다.
질문에 답하는 데 필요한 문서의 n 번호를 관련 높은 순서로 최대 {n}개 골라라.
- 문서 머리의 [건물 이름]이 질문 대상과 달라도 본문이 질문 대상을 다루면 고른다. 예: 집현전 질문에는 '수정전 자리에 집현전이 있었다'는 수정전 문단을 고른다.
- 본문이 질문 대상을 다루지 않는 문서는 고르지 않는다.
- 반드시 1개 이상 고른다. 질문과 가장 가까운 문서라도 고른다.
n 번호만 쉼표로 구분해 출력하라. 문서 본문의 숫자(연도, 칸 수)를 쓰지 않는다."""


def label(doc):
    """문서 이름: 전각 '[근정전 조정 Geunjeongjeon Jojeong] ...' → '근정전 조정', 용어 '답도(踏道, ...): ...' → '답도'"""
    if m := re.match(r'\[([^\]]*)\]', doc):
        return ' '.join(w for w in m[1].split() if re.search('[가-힣]', w))
    return re.split(r'[(:]', doc, maxsplit=1)[0]


def show(title, items=()):
    """SHOW_STAGES일 때 단계 결과를 바로 출력. items = (문서 id, 본문)"""
    if SHOW_STAGES:
        print(title + ''.join(f'\n    {i} {label(d)}' for i, d in items), flush=True)


def select(question, docs, n=8):
    """후보 중 답하는 데 필요한 문서 최대 n개 (LLM이 고름)"""
    if not docs:
        return []
    listing = '\n'.join(f'<doc n="{i}">{d}</doc>' for i, d in enumerate(docs, 1))  # 0번부터 매기면 0번을 안 고름
    text = llm(SELECT.format(n=n), f'<documents>\n{listing}\n</documents>\n\n질문: {question}', 50)
    show(f'[3] AI 응답 원문: {text.strip()!r}')
    picked = dict.fromkeys(int(x) - 1 for x in re.findall(r'\d+', text) if 0 < int(x) <= len(docs))
    return [docs[i] for i in list(picked)[:n]]


def add_fixed(col, where, fixed):
    """where 에 맞는 문서를 문단 순서대로 fixed({id: 문서})에 넣음. 전각이면 그 전각에 나오는 용어도
    (용어집의 영문 표기를 쓰게 하려고 — 근정전 22개. 후보로 돌리면 답도 등이 빠짐). 길 묻기·코스도 이걸로 문서를 고정함"""
    got, terms = col.get(where=where), col.get(where={'type': 'term'})
    for i, d, m in sorted(zip(got['ids'], got['documents'], got['metadatas']),
                          key=lambda x: (x[0][0], int(x[0].rsplit('-', 1)[1]))):  # 전각 문단 순서대로
        fixed[i] = d
        if m['type'] == 'building':
            tag = f"{m['serial']} {m['name']}"
            for ti, td, tm in zip(terms['ids'], terms['documents'], terms['metadatas']):
                if tag in tm.get('buildings', '').split(', '):
                    fixed[ti] = td
    return got


def retrieve(col, names, question, stages=None, korean=None):
    """고정: 질문에 나온 전각의 해설 문단 전부, 질문에 나온 용어, 그 전각의 용어(영문 표기용).
    후보: 용어를 언급한 전각 문단 용어당 5개, 벡터 검색 25개, 키워드 검색 25개 → LLM이 최대 8개 고름.
    stages에 dict를 넘기면 단계별 문서 id를 채움 (eval_retrieval.py가 씀). korean = 미리 해 둔 to_korean(question) 결과 (reply 가 넘김)"""
    fixed, cand = {}, {}
    s = stages if stages is not None else {}
    search = question if re.search('[가-힣]', question) else korean or to_korean(question)  # 문서가 한국어라 영어 질문은 벡터 검색이 약함
    show(f'[0] 검색어: {search}' + ('' if search == question else ' (외국어 질문 번역)'))
    # 태국어 질문은 사용자가 쓴 음역이 명칭과 다를 수 있어 번역문에서도 이름을 찾음
    s['term'], s['names'] = [], named(names, question + ' ' + search if THAI.search(question) else question)
    for n in s['names']:
        got = add_fixed(col, {'name': n}, fixed)
        if got['metadatas'] and got['metadatas'][0]['type'] == 'term':
            # 용어를 언급한 전각 문단 중 질문과 가까운 5개 (영어 질문은 벡터 검색만으로는 '수정전 자리의 집현전' 문단을 못 찾음)
            rel = col.query(query_texts=[search], n_results=5, where={'type': 'building'},
                            where_document={'$contains': re.sub(r'\(.*?\)', '', n.split('/')[0]).strip()})
            cand.update(zip(rel['ids'][0], rel['documents'][0]))
            s['term'] += rel['ids'][0]
    show(f"[1] 고정 {len(fixed)}개 ({', '.join(s['names']) or '이름 없음'})", fixed.items())
    # 후보는 넓게 (잡상은 벡터 9위·키워드 7위라 상위 5개로는 못 찾음)
    hits = col.query(query_texts=[search], n_results=25)
    show(f"[2-1] 임베딩 {len(hits['ids'][0])}개", zip(hits['ids'][0], hits['documents'][0]))
    kw = keyword_search(col, search, 25)
    show(f'[2-2] 키워드 {len(kw)}개', [(i, d) for i, d, _ in kw])
    show(f"[2-3] 용어 문단 {len(s['term'])}개", [(i, cand[i]) for i in s['term']])
    cand.update(zip(hits['ids'][0], hits['documents'][0]))
    cand.update((i, d) for i, d, _ in kw)
    show(f'[2] 후보 {sum(i not in fixed for i in cand)}개 → AI에게 넘김')
    # 영어 질문은 원문과 번역을 함께 줌 (원문만 주면 '없음'이 잦고, 번역만 주면 뜻이 틀어진 번역에 끌려감)
    picked = select(question if search == question else f'{question}\n({search})',
                    [d for i, d in cand.items() if i not in fixed])
    by_doc = {d: i for i, d in cand.items()}
    s.update(search=search, fixed=list(fixed), vector=hits['ids'][0], keyword=[i for i, _, _ in kw],
             picked=[by_doc[d] for d in picked])
    show(f'[3] AI 고름 {len(picked)}개', [(by_doc[d], d) for d in picked])
    return list(fixed.values()) + picked


def drop_bad_parens(answer, context, language):
    """프롬프트로 막아도 남는 괄호 오류를 지움: '수정전(수정전)' 반복, '수정전(수종전)'처럼 문서에 없는 한글.
    '오른쪽(동쪽)'처럼 문서에 있는 말은 둠. 영어 답변의 '(集賢殿)'은 문서의 '집현전(集賢殿)'을 보고 '(집현전)'으로, 못 찾으면 지움"""
    if language != '한국어':
        hangul = {h: k for k, h in re.findall(r'([가-힣]+)\(([一-鿿]+)', context)}
        answer = re.sub(r' ?\(([一-鿿]+)\)', lambda m: f' ({hangul[m[1]]})' if m[1] in hangul else '', answer)
    answer = re.sub(r'([가-힣]+)\(\1\)', r'\1', answer)
    return re.sub(r'\(([가-힣 ]+)\)', lambda m: m[0] if m[1] in context else '', answer)


def answer_language(question):
    """답변 언어. 언어를 직접 요청하면 그대로('수정전을 영어로 설명해' → English), 아니면 질문 언어를 따름.
    한글 유무만 보면 '영어로' 질문이 한국어 괄호 규칙(한자)으로 답해짐"""
    if re.search(r'영어로|영문으로|\bin English\b', question, re.I):
        return 'English'
    if re.search(r'한국어로|한글로|\bin Korean\b', question, re.I):
        return '한국어'
    if re.search(r'태국어로|in Thai', question, re.I) or THAI.search(question):
        return 'ภาษาไทย'
    return '한국어' if re.search('[가-힣]', question) else 'English'


def answer(col, names, question, stages=None):
    """(답변, context, 사용한 문서 메타데이터). 메타데이터는 link_names·카드에 씀. stages는 retrieve와 같음"""
    s = stages if stages is not None else {}
    text, context = answer_docs(retrieve(col, names, question, s), question, answer_language(question))
    return text, context, col.get(ids=s['fixed'] + s['picked'])['metadatas']


# 태국어 답변 끝에 가끔 붙는 스팸 문구: 'เครดิตฟรี'(무료 크레딧), 'ทดลองใช้ฟรี'(무료 체험). DB·프롬프트엔 없고 모델 출력에서 생김.
# 'ฟรี'(무료)가 든 마지막 어절 하나를 지움 — DB 문서 585개에 'ฟรี'가 한 번도 없어서 정상 답변이 이 말로 끝날 일이 없음
NOISE = re.compile(r'\s+\S*ฟรี\S*[\s.]*$')
# 마크다운 기호: 화면(FE)은 [이름](card:..) 링크만 그리고 나머지는 글자 그대로 보임. 지시문으로 막아도 코스 소개에 1. **이름** 이 나옴 (리포트_1128)
MD_LINE = re.compile(r'^[ \t]*(#{1,6}[ \t]+|[-*•][ \t]+|\d{1,2}[.)][ \t]+)', re.M)


def unmark(text):
    """굵게·기울임(**, __, *)과 줄 앞 제목·글머리·번호(#, -, 1.)를 지움. 카드 링크 [..](card:..) 는 그대로"""
    return MD_LINE.sub('', re.sub(r'\*\*|__|(?<![\w*])\*(?=\S)|(?<=\S)\*(?![\w*])', '', text))


assert unmark('1. **[경회루](card:b-173)**: 연못 위 누각\n- *향원정*\n## 끝') == '[경회루](card:b-173): 연못 위 누각\n향원정\n끝'
assert unmark('No. **[Jeongjeon](card:t-1)** is 2*3') == 'No. [Jeongjeon](card:t-1) is 2*3'
assert unmark('1592년에 불탔다. 1.5배') == '1592년에 불탔다. 1.5배'


def answer_docs(docs, question, language):
    """정해진 문서로만 답변 (검색 없음) → (답변, context). 일반 질문·길 묻기·코스 설명이 같은 규칙(SYSTEM)을 씀"""
    context = '\n\n'.join(docs)
    text = llm(SYSTEM.format(context=context, language=language), question, 2048)
    return NOISE.sub('', drop_bad_parens(unmark(text), context, language)), context


INTENT = """경복궁 관람객의 말을 분류하라.
- route: 어떤 건물·문의 위치나 가는 길을 묻는다. 예: "교태전 어떻게 가?", "경회루 어디야?", "Where is Gyeonghoeru?", "근정전까지 길 알려줘". to = <places> 의 id.
- course: 여러 곳을 둘러보는 코스·동선·투어를 짜 달라고 한다. 예: "40분 코스 짜줘", "왕비 이야기 위주로 둘러볼 곳 추천해줘", "Plan a 1-hour tour".
  한 곳의 위치만 물으면 route 다.
- amenity: 가까운 화장실(restroom), 벤치·앉을 곳(bench), 식수대·마실 물(water)을 찾는다. amenity = 그 종류.
- question: 그 밖의 모든 것 (건물 설명·역사·용어 등). 예: "근정전이 뭐야?", "교태전에는 누가 살았어?"
route 가 아니면 to 는 null, amenity 가 아니면 amenity 는 null.

standalone: <history>(앞 대화)가 있으면 마지막 말을 앞 대화 없이도 뜻이 통하는 질문으로 다시 쓴다. 마지막 말과 같은 언어로 쓴다.
- 지시어·생략된 대상(건물·용어·인물)은 앞 대화에 나온 이름으로 바꾼다. 예: (교태전 대화 뒤) "거기는 누가 살았어?" → "교태전에는 누가 살았어?"
- 대상이 둘 이상이면 모두 쓴다. 예: (근정전·교태전 대화 뒤) "둘 중 어디가 더 커?" → "근정전과 교태전 중 어디가 더 커?"
- 생략된 물음은 앞 질문에서 이어 쓴다. 예: ("교태전은 언제 지었어?" 뒤) "그럼 근정전은?" → "근정전은 언제 지었어?"
- 마지막 말이 스스로 대상을 가지면 "그럼"·"그러면" 같은 이음말만 빼고 그대로 쓴다. 예: (강녕전 대화 뒤) "그럼 왕비는 어디서 지냈어?" → "왕비는 어디서 지냈어?"
- 앞 질문 문장을 standalone 에 붙이지 않는다. standalone 은 질문 하나다.
- 앞 대화와 상관없는 말(입장료, 인사, 새 주제)이나 <history>가 없으면 마지막 말을 글자 그대로 쓴다.
- 마지막 말 끝에 괄호로 붙은 이름은 관람객이 지금 서 있는 곳이다. "여기 뭐야?", "지금 위치 설명해줘", "Where am I?"처럼 지금 있는 곳을 묻는 말은
  route 가 아니라 question 이고, standalone 은 그 곳이 무엇인지 묻는 질문으로 쓴다. 예: "지금 위치 설명해줘 (근정전)" → "근정전은 어떤 곳이야?"
  지금 있는 곳 자체를 묻는 말에만 그렇게 한다. 다른 것을 찾는 말은 원래대로 분류한다: "여기 근처 화장실 (근정전)" → amenity, "여기서 40분 코스 짜줘 (근정전)" → course.
kind·to·amenity 는 standalone 기준으로 정한다.

<places>
{places}
</places>"""
AMENITY = {'restroom': ('화장실', 'restrooms', 'ห้องน้ำ'), 'bench': ('벤치', 'benches', 'ม้านั่ง'), 'water': ('식수대', 'drinking fountains', 'จุดน้ำดื่ม')}


def places(col, _cache={}):
    """{nameId: 메타데이터} — 길 묻기 목적지 후보 (DB 전각 문서의 nameId)"""
    if col.name not in _cache:
        _cache[col.name] = {m['nameId']: m for m in col.get(where={'type': 'building'})['metadatas'] if m.get('nameId')}
    return _cache[col.name]


def plain(text):
    """카드 링크 '[근정전](card:b-160)' → '근정전'"""
    return re.sub(r'\[([^\]]*)\]\(card:[^)]*\)', r'\1', text or '')


def intent(col, question, history=()):
    """{kind: route|amenity|course|question, to: nameId|None, amenity: restroom|bench|water|None, standalone: 독립 질문}.
    LLM 이 목록(enum) 안에서만 고름. history(최근 3턴)가 있으면 같은 호출에서 후속 질문을 독립 질문(standalone)으로 다시 씀"""
    ps = places(col)
    listing = '\n'.join(f"{i}: {m['name']} / {m.get('name_en') or ''} / {m.get('name_th') or ''}" for i, m in ps.items())
    schema = {'type': 'object', 'additionalProperties': False, 'required': ['kind', 'to', 'amenity', 'standalone'], 'properties': {
        'kind': {'type': 'string', 'enum': ['route', 'amenity', 'course', 'question']},
        'to': {'anyOf': [{'type': 'string', 'enum': list(ps)}, {'type': 'null'}]},
        'amenity': {'anyOf': [{'type': 'string', 'enum': list(AMENITY)}, {'type': 'null'}]},
        'standalone': {'type': 'string'}}}
    # ponytail: 앞 답변은 앞 400자만 (대상 이름은 보통 앞에 나옴). 뒤쪽 이름을 놓치면 늘릴 것
    past = ''.join(f"<turn>\n질문: {h['question']}\n답변: {plain(h['answer'])[:400]}\n</turn>\n" for h in history[-3:])
    user = f'<history>\n{past}</history>\n\n마지막 말: {question}' if past else question
    it = llm_json(INTENT.format(places=listing), user, 300, schema=schema)
    it['standalone'] = past and it['standalone'].strip() or question  # 앞 대화가 없으면 원문 그대로
    show(f"[-] 의도 {it['kind']}" + (f" · 다시 씀: {it['standalone']}" if it['standalone'] != question else ''))
    return it


def glosses(col, _cache={}):
    """카드 링크 색인 (cards.gloss_index: DB 풀이 + 검수한 별칭 aliases.json). 서버 시작 뒤 처음 한 번 만듦 (약 2초)"""
    if col.name not in _cache:
        path = os.path.join(os.path.dirname(__file__), 'aliases.json')
        aliases = json.load(open(path, encoding='utf-8')) if os.path.exists(path) else None
        _cache[col.name] = gloss_index(col.get()['metadatas'], aliases)
    return _cache[col.name]


# 지금 있는 곳을 묻는 말 ("지금위치 설명해", "여기 뭐야?", "Where am I?"). 폰이 here 를 보냈으면 그곳 이름을 붙임
HERE = re.compile(r'여기|이곳|이 곳|(지금|현재|내|제)\s*위치|\b(here|where am i|this place)\b|ที่นี่|ตรงนี้', re.I)


def prepare(col, names, question, here=None):
    """지금 위치 질문 → here(폰이 판정한 지금 있는 곳의 POI id)의 이름을 질문 언어로 붙인 질문. LLM 호출 없음.
    '지금위치 설명해' → '지금위치 설명해 (근정전)', 'Where am I?' → 'Where am I? (Geunjeongjeon)'.
    질문에 이미 이름이 있거나 here 가 모르는 id 면 그대로. 앞 대화(history)는 intent 가 같은 호출에서 다시 씀"""
    m = here and HERE.search(question) and not named(names, question) and places(col).get(here)
    if not m:
        return question
    field = 'name_th' if THAI.search(question) else 'name' if re.search('[가-힣]', question) else 'name_en'
    q = f"{question} ({re.sub(r'\s*\(.*', '', m.get(field) or m['name']).strip()})"
    show(f'[-] 지금 위치: {q}')
    return q


def clean_history(history):
    """요청 본문의 history → 최근 3턴 [{question, answer}]. 형식이 틀린 항목은 버림, question 은 300자까지 (폰·BE 가 그대로 넘겨도 되게)"""
    return [{'question': h['question'][:300], 'answer': h['answer']} for h in (history if isinstance(history, (list, tuple)) else [])
            if isinstance(h, dict) and isinstance(h.get('question'), str) and isinstance(h.get('answer'), str)][-3:]


# DB 전각 메타가 없는 이름 (코스 자연 지점 + 궁 이름): {한글: (영문, 태국어)}. course-input.json 은 생성물이라 여기 둠
# 경회지·대은암천 외에는 DB text_en·text_th 에 쓰인 표기 그대로. 경회지·대은암천은 DB 에 없어 음역 (검수 필요)
OTHER_NAMES = {
    '경복궁': ('Gyeongbokgung (Palace)', 'คยองบกกุง (พระราชวัง)'),
    '향원지': ('Hyangwonji (Pond)', 'ฮยังวอนจี (สระน้ำ)'),
    '경회지': ('Gyeonghoeji (Pond)', 'คยองฮเวจี (สระน้ำ)'),
    '녹산': ('Noksan (Wooded Hill)', 'นกซัน (เนินป่า)'),
    '열상진원샘': ('Yeolsangjinwon (Spring)', 'ยอลซังจินวอน (บ่อน้ำ)'),
    '대은암천': ('Daeeunamcheon (Stream)', 'แทอึนอัมชอน (ลำธาร)'),
}


def foreign_name(col, ko, language, nid=None):
    """한글 이름의 영문·태국어 공식 표기 전체 ('ซาจองจอน (ท้องพระโรงทรงงาน)'). 모르면 None"""
    m = places(col).get(nid or '') or next((m for m in places(col).values() if m['name'] == ko), None)
    i = language == 'ภาษาไทย'
    return (m and m.get('name_th' if i else 'name_en')) or (OTHER_NAMES[ko][i] if ko in OTHER_NAMES else None)


def name_rows(col, context, question=''):
    """넣은 문서·질문에 이름만 나오고 머리([한글 | 영문 | 태국어])는 없는 건물·자연 지점 → 그 머리 줄.
    코스는 대표 전각 문서만 넣어서 만춘전·천추전 같은 곁채는 태국어 명칭을 몰라 한글로 남음 (gunggeum-ai-llm-gps#6)
    용어집 끝 '관련 전각:' 목록은 본문이 아니라서 뺌 (안 빼면 거의 모든 건물이 걸려 64줄)"""
    body = re.sub(r'관련 전각:[^\n]*', '', context) + '\n' + question
    names = [(m['name'], m.get('name_en') or '', m.get('name_th') or '') for m in places(col).values()]
    return [f'[{ko} | {en} | {th}]' for ko, en, th in names + [(k, *v) for k, v in OTHER_NAMES.items()]
            if ko in body and f'[{ko} |' not in context]


def answer_in(col, docs, question, language, metas):
    """(카드 링크까지 단 답변, context). 카드는 코드로만 검 (cards.link: 이름 매칭 + DB 풀이·별칭, 넣은 문서의 카드만)"""
    extra = []
    if language != '한국어':
        rows = name_rows(col, '\n\n'.join(docs), question)
        extra += ['건물 이름 표기:\n' + '\n'.join(rows)] if rows else []
        # 넣은 문서의 DB 번역 (검수본). 한국어만 주면 '오문'→'โอ문', '취향교'→'เช취ฮยาง' 처럼 음역하다 한글이 섞임 (#8)
        tr = [t for t in dict.fromkeys(m.get('text_th' if language == 'ภาษาไทย' else 'text_en') for m in metas) if t]
        extra += [f'위 문서의 {language} 번역 (내용은 같음. 이름·용어는 이 번역의 표기를 쓴다):\n' + '\n\n'.join(tr)] if tr else []
    text, context = answer_docs(docs + extra, question, language)
    return link(text, metas, language, glosses(col), context), context


# ---- 시간 줄이기 (리포트_1123–1128). 낱말은 넓게: 규칙이 틀리면 답이 바뀌고, 넓으면 AI 호출이 한 번 더 들 뿐.
# 낱말 목록은 평가 질문 세트(리포트_1117·1125, 1128 새평가 1–3차)로 맞춤. 새 표현이 나오면 더할 것

# 규칙 의도: 앞 대화가 없고, 질문에 DB 이름이 있고, 길·편의시설·코스·지금 위치로 읽힐 낱말이 하나도 없으면 의도 호출 없이 question
SUSPECT = re.compile(
    r'어디|어딨|어떻게 가|위치|가는|가려|가야|가자|가고|갈래|갈까|길|데려|안내|근처|가까|'
    r'걸려|걸리|거리|지도|출구|입구|나가|들어가|찾아|방향|쪽으로|멀|미터|'
    r'화장실|벤치|앉|쉬|쉴|휴식|식수|음수|마실|마시|목말|'
    r'코스|투어|둘러|동선|돌아보|산책|\d+\s*분|몇 ?분|시간|추천|구경|보고 싶|가볼|가 볼|볼만|볼 만|만한 곳|'
    r'여기|이곳|이 곳|지금|현재|'
    r'\b(where|whereabouts|go|going|get to|way|directions?|direct|route|navigate|take me|bring me|lead|guide|head|find|near|nearest|close|'
    r'maps?|located|location|far|distance|exit|entrance|how long|'
    r'restrooms?|toilets?|bathrooms?|washrooms?|benche?s?|sit|seat|rest|water|drink|thirsty|fountain|'
    r'tour|course|itinerary|walk|walking|plan|minutes?|hours?|recommend|visit|see|spots?|'
    r'here|this place|where am i)\b|'
    r'ไหน|ไป|ทาง|นำทาง|ใกล้|แผนที่|ตั้งอยู่|ระยะ|ไกล|พา|กี่นาที|'
    r'ห้องน้ำ|นั่ง|พัก|น้ำ|ทัวร์|เส้นทาง|เดิน|นาที|ชั่วโมง|แนะนำ|เที่ยว|ดู|ที่นี่|ตรงนี้',
    re.I)
# 길 묻기 소개 미리 시작: 가다류는 지금 질문·앞 대화에서, 어디류는 지금 질문에서만 목적지를 짐작 ("그건 어디 있어?" 는 위치·사실 질문이 많음)
GO = re.compile(r'어떻게 가|가는 길|길 알려|길 좀|데려|가고 싶|가려면|'
                r"\b(how (do|can) i get|way to|take me|directions?|get there)\b|"
                r'ไป.*(ยังไง|อย่างไร)|ทางไป|พาไป|อยากไป', re.I)
WHERE = re.compile(r"어디야|어디 있|어디에 있|어딨|걸려|\b(where is|where's|how (long|many minutes))\b|อยู่ที่ไหน|กี่นาที", re.I)
AMENITY_WORDS = re.compile(r'화장실|벤치|식수|앉을|\b(restrooms?|toilets?|bathrooms?|benche?s?|water)\b|ห้องน้ำ|ม้านั่ง|น้ำดื่ม', re.I)
# 코스 미리 시작
COURSEISH = re.compile(r'코스|투어|둘러|동선|돌아보|산책|\d+\s*분|\btour\b|\bcourse\b|itinerary|\bwalk\b|minutes?\b|ทัวร์|เส้นทาง|นาที', re.I)
# ponytail: 프로세스 하나에 스레드 풀 하나. 요청이 몰려 미리 시작이 줄 서면 늘릴 것
SPEC = ThreadPoolExecutor(max_workers=16)
ROUTE_CACHE = {}  # (목적지 nameId, 답변 언어) → (응답, context). 최대 71곳 × 3언어


def rule_intent(question, history, names):
    """확실한 일반 질문이면 intent 와 같은 모양의 dict (LLM 없음), 아니면 None.
    질문에 DB 이름이 없으면 넘김: 대상 없는 말("처음 왔는데 하루종일 어떻게 돌면 좋아요?")은 코스·길일 수 있음"""
    if history or SUSPECT.search(question) or not named(names, question):
        return None
    return {'kind': 'question', 'to': None, 'amenity': None, 'standalone': question}


def first_place(col, names, text, single=False):
    """text 에 처음 나온 건물(길 묻기 목적지 후보) nameId. single=True 면 둘 이상일 때 None"""
    by_name = {m['name']: nid for nid, m in places(col).items()}
    found = [n for n in named(names, text) if n in by_name]
    if not found or (single and len(found) > 1):
        return None
    t = key(text)
    pos = {n: min((t.find(k) for k in names[n] if k in t), default=len(t)) for n in found}
    return by_name[min(found, key=pos.get)]


def guess_route(col, names, question, history):
    """길 묻기 목적지 짐작 (LLM 없음). 맞히면 소개를 의도 판단과 동시에 시작할 수 있음"""
    go = GO.search(question)
    if not (go or WHERE.search(question)) or AMENITY_WORDS.search(question):
        return None
    if named(names, question):  # 지금 질문에 이름이 있으면 그것만 봄 ("근정전에서 경회루 어떻게 가?" 처럼 둘이면 모름)
        return first_place(col, names, question, single=True)
    if not go:
        return None
    for h in reversed(history):  # "거기 어떻게 가?": 최근 턴부터 질문 → 답변 순으로 처음 나온 건물
        for t in (h['question'], plain(h['answer'])):
            if nid := first_place(col, names, t):
                return nid
    return None


def route_answer(col, to, language):
    """길 묻기 답변: 목적지 문서로 짧은 소개 + 카드 링크 (검색·고르기 없이 문서 고정). 입력이 (to, language)로만 정해져 ROUTE_CACHE 에 둠"""
    if (to, language) not in ROUTE_CACHE:
        fixed = {}
        add_fixed(col, {'type': 'building', 'nameId': to}, fixed)
        name = places(col)[to]['name']
        # ponytail: "가는 길 + 뭐하는 곳" 섞인 질문도 짧은 소개만. 길게 원하면 일반 질문으로 다시 물으면 됨
        text, context = answer_in(col, list(fixed.values()), f'{name}을(를) 2~3문장으로 짧게 소개하라: 무엇인지, 가서 무엇을 볼 수 있는지. '
                                  f'위치·방향·가는 길은 지도가 안내하므로 쓰지 않는다. {language}로 쓴다.', language,  # 지시문이 한국어라 안 적으면 곤녕합 등은 한국어로 답함
                                  col.get(ids=list(fixed))['metadatas'])
        ROUTE_CACHE[(to, language)] = ({'answer': text, 'language': language, 'action': {'type': 'route', 'to': to}}, context)
    return ROUTE_CACHE[(to, language)]


def reply(col, names, question, history=(), here=None, planner=None, nearest=None):
    """(POST /api/ask 응답 {answer, language, action}, 넣은 문서 context). 길·편의시설은 어디로인지만 정하고, 실제 길은 폰(route.mjs)이 계산.
    길 묻기 답변 = 목적지 문서로 짧은 소개 + 카드 링크 (검색·고르기 없이 문서 고정).
    history = 이전 턴 [{question, answer}] (폰이 보냄) → 후속 질문을 독립 질문으로 바꿔서 처리. here = 지금 있는 곳 POI id (폰이 보냄)
    planner = course.Planner — 코스 요청이면 /api/course 와 같은 코스를 action 으로 돌려줌 (없으면 일반 질문으로).
    nearest = 가장 가까운 POI id (폰 judge.where(Infinity)) — 코스 출발에만 씀. here 는 전각 30m 안일 때만 와서 길 위에선 없음 → 광화문 출발이 됨
    의도 판단 전에 규칙 의도를 보고, 아니면 길 묻기 소개·코스·번역을 의도 판단과 동시에 시작해 의도 결과와 맞을 때만 씀"""
    history = clean_history(history)
    here, nearest = (x if isinstance(x, str) else None for x in (here, nearest))
    language = answer_language(question)  # 원래 질문 기준 (다시 쓴 질문 말고)
    asked = prepare(col, names, question, here)
    it, early = rule_intent(asked, history, names), {}
    if it:
        show('[-] 의도 question (규칙)')
    else:
        to = guess_route(col, names, asked, history)
        if to and to != here and (to, language) not in ROUTE_CACHE:
            early['route'] = (to, SPEC.submit(route_answer, col, to, language))
        if planner and COURSEISH.search(question):
            early['course'] = SPEC.submit(planner.make, asked, language, nearest or here)  # 아래 코스 분기와 같은 인자
        if not re.search('[가-힣]', asked):
            early['korean'] = SPEC.submit(to_korean, asked)  # retrieve 가 standalone 으로 부르는 번역과 같은 호출
        it = intent(col, asked, history)
    question = it['standalone']
    same = question == asked  # 의도가 질문을 다시 쓰지 않았으면 미리 시작한 코스·번역의 입력이 같음
    if it['kind'] == 'route' and it['to'] == here:  # 지금 서 있는 곳으로 길 안내는 뜻이 없음 ("지금 위치 설명해줘"가 route 로 분류될 때) → 설명
        it['kind'] = 'question'
    if it['kind'] == 'amenity' and it['amenity']:
        ko, en, th = AMENITY[it['amenity']]
        text = {'English': f'Showing the nearest {en} on the map.', 'ภาษาไทย': f'แสดง{th}ที่ใกล้ที่สุดบนแผนที่'}.get(
            language, f'가까운 {ko}을 지도에 표시합니다.' if ko == '화장실' else f'가까운 {ko}를 지도에 표시합니다.')
        return {'answer': text, 'language': language, 'action': {'type': 'amenity', 'category': it['amenity']}}, ''
    if it['kind'] == 'course' and planner:
        c = early['course'].result() if same and 'course' in early else planner.make(question, language, nearest or here)
        return {'answer': c['answer'], 'language': language, 'action': {'type': 'course', 'course': c['course']}}, ''
    if it['kind'] == 'route' and it['to']:
        to, f = early.get('route', (None, None))
        return f.result() if to == it['to'] else route_answer(col, it['to'], language)
    s = {}
    korean = early['korean'].result() if same and 'korean' in early else None
    docs = retrieve(col, names, question, s, korean)  # 검색·고르기는 그대로 (외국어 질문 번역 포함)
    text, context = answer_in(col, docs, question, language, col.get(ids=s['fixed'] + s['picked'])['metadatas'])
    return {'answer': text, 'language': language, 'action': None}, context


def ask(col, names, question, debug=False, history=()):
    r, context = reply(col, names, question, history)
    print(r['answer'] + (f"\n[action] {json.dumps(r['action'], ensure_ascii=False)}" if r['action'] else ''))
    if debug:
        print('\n--- 검색된 청크 ---\n' + context)
    return r


def main():
    debug = '--debug' in sys.argv
    question = ' '.join(a for a in sys.argv[1:] if a != '--debug')
    col = Collection()
    names = name_keys(col)
    if question:
        return ask(col, names, question, debug)
    print('경복궁 해설 챗봇입니다. 빈 줄이나 exit 입력 시 종료.')
    history = []
    while (question := input('\n질문> ').strip()) not in ('', 'exit', 'quit'):
        history.append({'question': question, 'answer': ask(col, names, question, debug, history)['answer']})


if __name__ == '__main__':
    main()
