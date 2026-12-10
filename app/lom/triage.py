"""Request triage: classify a prompt / conversation / task description into what it needs from a model.

Standard library only. Three layers, combined in log space:

1. a multinomial naive Bayes model over unigrams + bigrams (stop words removed, light stemming), trained at import
   time on the seed corpus in triage_corpus.py;
2. structural signals that bag-of-words misses: code fences and syntax, stack traces, SQL, LaTeX and equations,
   tool definitions and tool-call messages, "translate into <language>", JSON/schema requests, images;
3. weighting by source: an explicit task description counts double, the latest user turn more than older turns.

The task-type posterior is mapped onto the seven use-case dimensions (coding, agentic, reasoning, math, chat, multimodal,
enterprise) that the ranker scores with, plus complexity, needs (tools, vision, long context, structured output), language and a
token estimate.
"""

import math
import re
from collections import Counter

from .triage_corpus import COMPLEXITY_EXAMPLES, EXAMPLES, TASKS

DIMENSIONS = ("coding", "agentic", "reasoning", "math", "chat", "multimodal", "enterprise")
SPARSE = ("math", "multimodal", "enterprise")  # fewer benchmarks, so fewer models have a score
STOP = set("""a an the and or but if then else of to in on at for from by with without about into over under is are was
were be been being am do does did done have has had having i me my we our you your he she it its they them their this
that these those there here what which who whom whose when where why how can could should would will shall may might
must please pls thanks thank just also very so as not no yes up out than too more most some any all each other such
only own same few both again further once let lets get got make made like want need help me us im ive id youre""".split())
WORD = re.compile(r"[a-z][a-z0-9+#.'-]*[a-z0-9+#]|[a-z]")

LANGS = {
    "es": set("el la los las de que y en un una por con para es no se lo como más pero sus le ya o este sí porque esta entre cuando muy sin sobre también me hasta hay donde quien desde todo nos durante todos uno les ni contra otros ese eso ante ellos e esto mí antes algunos qué unos yo otro otras otra él tanto esa estos mucho quienes nada muchos cual poco ella estar estas algunas algo nosotros".split()),
    "fr": set("le la les de des du un une et en est que qui dans pour pas sur au avec ce cet il elle ne se plus par son sont mais ou comme nous vous leur tout cette ont été aux ces je tu trois deux points".split()),
    "de": set("der die das und ist nicht ein eine zu den von mit sich des auf für im dem auch es an werden aus er hat dass sie nach wird bei einer um am sind noch wie einem über einen so zum war haben nur oder aber vor zur bis mehr durch man ich du".split()),
    "pt": set("o a os as de que e do da em um uma para com não por mais se na no ao dos das como mas foi ele ela sua seu ou ser quando muito há nos já está eu também só pelo pela até isso".split()),
    "it": set("il lo la i gli le di che e un una per con non sono del della è nel alla da come più ma anche se questo questa ci si ho io tu".split()),
}
SCRIPTS = [("zh", re.compile(r"[\u4e00-\u9fff]")), ("ja", re.compile(r"[\u3040-\u30ff]")), ("ko", re.compile(r"[\uac00-\ud7af]")),
           ("ru", re.compile(r"[\u0400-\u04ff]")), ("ar", re.compile(r"[\u0600-\u06ff]")), ("hi", re.compile(r"[\u0900-\u097f]")),
           ("he", re.compile(r"[\u0590-\u05ff]")), ("th", re.compile(r"[\u0e00-\u0e7f]"))]
LANG_NAMES = {"en": "English", "es": "Spanish", "fr": "French", "de": "German", "pt": "Portuguese", "it": "Italian", "zh": "Chinese",
              "ja": "Japanese", "ko": "Korean", "ru": "Russian", "ar": "Arabic", "hi": "Hindi", "he": "Hebrew", "th": "Thai"}

# structural signals: (name, regex, {task: log-odds boost}, human-readable reason)
SIGNALS = [
    ("code_block", re.compile(r"```|^\s{4,}\S", re.M), {"code_generation": 1.2, "debugging": 1.0, "code_review": 1.2}, "contains code"),
    ("code_syntax", re.compile(r"\b(def|class|import|return|function|const|let|var|public|private|fn|func|struct|#include|=>|console\.log|print\()\b|[{};]\s*$", re.M),
     {"code_generation": 1.0, "debugging": 0.8, "code_review": 0.9}, "code syntax"),
    # structure, not words: an exception class named in a listing or a docstring is not an error
    ("stack_trace", re.compile(r"Traceback \(most recent call last\)|^\s*at [\w.$<>/]+ ?\(.*:\d+(?::\d+)?\)|\bline \d+, in \S|"
                               r"panicked at|segmentation fault|segfault|core dumped|stack ?trace|"
                               r"^\s*(?:[\w.]+\.)?\w*(?:error|exception)(?:\[\w+\])?:\s|\b(?:uncaught|unhandled) \w*(?:error|exception)\b",
                               re.I | re.M),
     {"debugging": 2.5}, "error output / stack trace"),
    ("file_ext", re.compile(r"\b[\w/-]+\.(py|js|ts|tsx|jsx|go|rs|java|kt|rb|php|cs|cpp|c|h|swift|sql|yaml|yml|toml|json|sh)\b"),
     {"code_generation": 0.6, "debugging": 0.5, "code_review": 0.6, "agentic": 0.3}, "file names"),
    ("sql", re.compile(r"\b(select\s+.+\s+from|insert\s+into|group\s+by|left\s+join|create\s+table)\b", re.I | re.S), {"data_analysis": 2.0}, "SQL"),
    ("math", re.compile(r"\\(frac|int|sum|sqrt|lim|begin\{)|[∫∑√π∞≤≥≠]|\b\d+\s*[\^*/]\s*\d+|\b[xyn]\s*[\^=]\s*\d|\bprove\b|\btheorem\b|\blemma\b|"
                        r"\b[a-z]\s*\(\s*[a-z]\s*\)\s*=|\b[a-z]\^[a-z0-9{(]|\b(?:minimum|maximum|derivative|integral|limit|roots?) of [a-z]\(", re.I),
     {"math": 2.0}, "mathematical notation"),
    ("step_by_step", re.compile(r"step[- ]by[- ]step|think (carefully|hard)|reason (through|carefully)|chain of thought|show your work", re.I),
     {"logic": 1.0, "math": 0.6}, "asks for careful reasoning"),
    ("translate", re.compile(r"\btranslat\w*\b.{0,40}\b(into|to|from)\b|\b(in|into) (spanish|french|german|japanese|chinese|korean|italian|portuguese|russian|arabic|hindi)\b", re.I),
     {"translation": 3.0}, "translation request"),
    ("summarize", re.compile(r"\b(summari[sz]e|summary|tl;?dr|key takeaways|recap|condense)\b", re.I), {"summarization": 2.2}, "summarization request"),
    ("structured", re.compile(r"\b(json|schema|yaml|csv|extract|classify|label|categori[sz]e|sentiment)\b", re.I), {"extraction": 1.4}, "structured output"),
    ("agent", re.compile(r"\b(tool|tools|function call|browse|browser|click|navigate|terminal|shell|execute|run the|deploy|agent|automate|api call|mcp)\b", re.I),
     {"agentic": 1.3}, "tool use / actions"),
    ("creative", re.compile(r"\b(story|poem|lyrics|haiku|fiction|screenplay|roleplay|character|limerick)\b", re.I), {"creative": 2.0}, "creative writing"),
    # a few cross-language cues, since the bag-of-words model only knows English
    ("ml_summarize", re.compile(r"总结|摘要|要約|まとめ|요약|resum[eo]n?\b|résum|zusammenfass|riassun|резюм|кратко", re.I), {"summarization": 2.5}, "summarization request (non-English)"),
    ("ml_translate", re.compile(r"翻译|翻訳|번역|tradu[cz]|übersetz|tradurr|перевед", re.I), {"translation": 3.0}, "translation request (non-English)"),
    ("ml_code", re.compile(r"代码|程序|函数|コード|関数|코드|código|programa[rc]|programm|código|funci[oó]n|код|функци", re.I), {"code_generation": 1.2, "code_review": 0.4}, "code (non-English)"),
    ("ml_math", re.compile(r"证明|方程|数学|証明|数学|증명|demostr|ecuaci[oó]n|beweis|gleichung|уравнен|доказ", re.I), {"math": 2.0}, "math (non-English)"),
    ("compliance", re.compile(r"\b(complian\w*|gdpr|hipaa|sox|regulat\w*|audit\w*|hallucinat\w*|fact[- ]?check\w*|disclosure|policy violation|pii)\b", re.I),
     {"compliance": 1.8}, "compliance / factual-accuracy language"),
    ("smalltalk", re.compile(r"^\W*(?:hi|hey|hello|yo|hiya|good (?:morning|afternoon|evening)|thanks?(?: you)?(?: so much| a lot)?|thx|ty|"
                             r"ok(?:ay)?|cool|great|nice|awesome|perfect|sounds good|got it|cheers|bye|see you|how are you(?: doing)?(?: today)?)"
                             r"(?:[\s,]+(?:there|again|so much|a lot|man|friend|buddy|mate|everyone|all|claude|hermes|you))*[\s\W]*$", re.I),
     {"conversation": 2.0}, "small talk"),
    ("question", re.compile(r"^\s*¿?(what|who|when|where|why|how|which|is|are|can|should|do|does|qu[eé]|c[oó]mo|cu[aá]l|pourquoi|comment|warum|wie|was)\b.{0,160}\?\s*$", re.I | re.S),
     {"conversation": 0.8}, "short question"),
]
COMPLEXITY_CUES = re.compile(r"\b(prove|derive|optimi[sz]e|architecture|design a|trade-?offs?|edge cases?|step by step|in depth|"
                             r"comprehensive|rigorous|multi-?step|refactor|end to end|production|scale|concurrency|benchmark)\b", re.I)
# requirements: modal words anywhere, and list items only when they are imperative (a bullet of data is not a constraint)
CONSTRAINTS = re.compile(r"\b(must|should|ensure|make sure|do not|don't|never|always|at least|at most|exactly|without breaking|"
                         r"no downtime|backwards? compatib\w*)\b|"
                         r"^\s*(?:[-*•]|\d+[.)])\s+(?:please\s+)?(?:add|use|avoid|handle|support|keep|include|validate|return|"
                         r"make|write|log|raise|reject|accept|retry|preserve|limit|cache|check|test|document|ensure|allow|"
                         r"prevent|guarantee|respect|store|expose)\b", re.I | re.M)
# words that make work hard whatever its length (docs/CHOOSER_REVIEW.md #3): concurrency, distribution, proofs,
# optimality, memory models, security, formal methods, regulation
HARD_TERMS = re.compile(
    r"\b(lock[- ]free|wait[- ]free|concurren\w*|thread[- ]safe|race conditions?|deadlocks?|livelock|atomics?|memory (?:model|ordering)|"
    r"distributed|consensus|raft|paxos|byzantine|partition\w*|linearizab\w*|replicat\w*|sharding|failover|zero[- ]downtime|"
    r"invariants?|proofs?|prove|derive|lower bound|upper bound|optimal\w*|asymptotic|amortized|np[- ]hard|induction|"
    r"theorem|converge\w*|borrow checker|lifetimes?|self[- ]referential|ownership|type (?:inference|checker|system)|"
    r"compiler|garbage collect\w*|query planner|heisenbug|memory leaks?|corrupt\w*|"
    r"cryptograph\w*|vulnerabilit\w*|reentrancy|threat model|exploit\w*|formal(?:ly)? (?:verif\w*|spec\w*)|model check\w*|"
    r"multi[- ]region|multi[- ]tenant|strict consistency|eventual(?:ly)? consisten\w*|p99|latency budget|"
    r"gdpr|hipaa|regulator\w*|jurisdictions?|compliance gaps?|architect\w*|end[- ]to[- ]end|migrat\w+ .{0,40}(?:live|production|zero))\b",
    re.I)
CX_HIGH_TASKS = ("math", "logic", "debugging", "agentic", "research")
# the answer itself must be machine-readable (docs/CHOOSER_REVIEW.md #10): asking for JSON output, not mentioning JSON
JSON_OUTPUT = re.compile(r"\b(?:respond|reply|answer|output|return|format|give (?:me|it|them)|print|extract|list|convert|turn)\w*\b.{0,60}?\b(?:in|as|into)\s+"
                         r"(?:a\s+|an\s+|valid\s+|strict\s+)?(?:json|yaml)\b|\b(?:json|yaml) only\b|\bonly (?:valid )?json\b|"
                         r"\bvalid json\b|\bjson (?:object|array) (?:with|containing|of)\b|\bmatch(?:es|ing)? (?:this|the) (?:json )?schema\b",
                         re.I)


# what a tool's name says about the work (docs/CHOOSER_REVIEW.md, #6): (kind, name pattern, {task: log-odds boost})
TOOL_KINDS = [
    ("code", re.compile(r"terminal|shell|bash|exec|run_?(?:command|code|cmd)|patch|apply_?diff|(?:write|edit|create|read)_?file|"
                        r"str_replace|git|python|repl|notebook|lint|pytest|compile|build|search_?files|grep"),
     {"code_generation": 1.0, "debugging": 0.6, "agentic": 0.6}),
    ("browser", re.compile(r"browser|click|navigate|screenshot|computer|mouse|keyboard|type_?text|scroll"),
     {"agentic": 1.2, "image_understanding": 0.5}),
    ("research", re.compile(r"web_?search|search_?web|fetch|crawl|scrape|extract_?url|web_?extract|wiki|arxiv|lookup|retriev"),
     {"research": 1.2}),
    ("data", re.compile(r"sql|query|database|\bdb|table|sheet|csv|bigquery|snowflake|dataframe|pandas"), {"data_analysis": 1.2}),
    ("workplace", re.compile(r"e?mail|calendar|slack|crm|salesforce|hubspot|jira|ticket|drive|notion|confluence|message"),
     {"writing": 0.6, "agentic": 0.4, "compliance": 0.3}),
    ("delegate", re.compile(r"delegate|spawn|sub_?agent|todo|planner"), {"agentic": 0.8, "logic": 0.4}),
    ("vision", re.compile(r"image|vision|ocr|pdf|photo"), {"image_understanding": 1.0}),
    ("math", re.compile(r"calculat|wolfram|sympy|\bmath"), {"math": 1.0}),
]
TOOL_BOOST_CAP = 2.5   # per task type, however many tools of one kind were called
MANY_TOOLS = (20, 50)  # tools on offer: above these, picking the right one gets harder

# a retry: the last answer did not work (docs/CHOOSER_REVIEW.md, #7)
RETRY = re.compile(
    r"\b(?:that'?s (?:wrong|incorrect|not (?:right|it|correct|what i (?:asked|wanted|meant)))|wrong answer|incorrect|"
    r"(?:still|again) (?:fails?|failing|broken|wrong|errors?|crash\w*|(?:does ?n[o']?t|did ?n[o']?t) work)|"
    r"(?:does ?n[o']?t|did ?n[o']?t|is ?n[o']?t|not) work(?:ing)?|same (?:error|problem|issue|bug|result)|try again|"
    r"you (?:broke|missed|forgot|ignored)|(?:that|this|it) broke|no,? (?:that|it)(?:'s| is)? (?:not|wrong)|not what i (?:asked|wanted))\b",
    re.I)
TOOL_FAILURE = re.compile(r"exit (?:code|status) [1-9]|exited with (?:code|status) [1-9]|returned non-?zero|\bFAILED\b|"
                          r"\b[1-9]\d* (?:failed|errors?)\b|Traceback \(most recent call last\)|command not found|"
                          r"^\s*(?:[\w.]+\.)?\w*(?:Error|Exception):\s", re.M)


def tool_kinds(names):
    """{kind: count} for tool names, by TOOL_KINDS (a name can be of several kinds)."""
    out = {}
    for n in names or ():
        low = str(n).lower()
        for kind, rx, _ in TOOL_KINDS:
            if rx.search(low):
                out[kind] = out.get(kind, 0) + 1
    return out


def tool_boosts(names, scale=1.0):
    """Task-type log-odds boosts for tools called (or on offer), capped per task type."""
    boosts = {}
    for n in names or ():
        low = str(n).lower()
        for _, rx, b in TOOL_KINDS:
            if rx.search(low):
                for t, v in b.items():
                    boosts[t] = boosts.get(t, 0.0) + v
    return {t: min(TOOL_BOOST_CAP, v) * scale for t, v in boosts.items()}


def called_tools(msgs):
    """Names of the tools the assistant called in `msgs` (OpenAI tool_calls / function_call), in order."""
    out = []
    for m in msgs or []:
        for tc in (m.get("tool_calls") or []) if isinstance(m, dict) else []:
            f = tc.get("function") if isinstance(tc, dict) else None
            if isinstance(f, dict) and f.get("name"):
                out.append(str(f["name"])[:80])
        fc = m.get("function_call") if isinstance(m, dict) else None
        if isinstance(fc, dict) and fc.get("name"):
            out.append(str(fc["name"])[:80])
    return out


def stem(w):
    for suf in ("ing", "edly", "ed", "ies", "es", "s", "ly"):
        if len(w) > len(suf) + 3 and w.endswith(suf):
            return w[: -len(suf)] + ("y" if suf == "ies" else "")
    return w


def tokens(text):
    words = [stem(w.strip(".'-")) for w in WORD.findall(text.lower())]
    words = [w for w in words if w and w not in STOP and len(w) > 1]
    return words + [f"{a}_{b}" for a, b in zip(words, words[1:])]


class NaiveBayes:
    def __init__(self, examples, alpha=0.5):
        self.alpha = alpha
        self.counts, self.totals, self.vocab = {}, {}, set()
        n = sum(len(v) for v in examples.values())
        self.prior = {}
        for label, docs in examples.items():
            c = Counter()
            for d in docs:
                c.update(tokens(d))
            self.counts[label], self.totals[label] = c, sum(c.values())
            self.vocab |= set(c)
            self.prior[label] = math.log(len(docs) / n)

    def log_scores(self, toks):
        """Per-label log likelihood + prior, for tokens weighted by counts (a Counter of token -> weight)."""
        v = len(self.vocab)
        out = {}
        for label, c in self.counts.items():
            denom = math.log(self.totals[label] + self.alpha * v)
            s = self.prior[label]
            for t, w in toks.items():
                if t in self.vocab:  # unseen words carry no evidence for any label
                    s += w * (math.log(c.get(t, 0) + self.alpha) - denom)
            out[label] = s
        return out


MODEL = NaiveBayes(EXAMPLES)
CX_MODEL = NaiveBayes(COMPLEXITY_EXAMPLES)  # difficulty (low / medium / high), on the same weighted evidence


def _softmax(d, temp=1.0):
    m = max(d.values())
    ex = {k: math.exp((v - m) / temp) for k, v in d.items()}
    z = sum(ex.values())
    return {k: v / z for k, v in ex.items()}


def _content_text(content):
    if isinstance(content, str):
        return content, 0
    text, images = [], 0
    for part in content or []:
        if not isinstance(part, dict):
            continue
        if part.get("type") in ("image_url", "image", "input_image"):
            images += 1
        elif isinstance(part.get("text"), str):
            text.append(part["text"])
    return "\n".join(text), images


def gather(prompt=None, messages=None, task=None):
    """Weighted text sources: [(text, weight, source)], plus conversation facts."""
    srcs, images, tool_msgs, turns = [], 0, 0, 0
    if task:
        srcs.append((task, 2.0, "task"))
    if prompt:
        srcs.append((prompt, 1.5, "prompt"))
    user_idx = [i for i, m in enumerate(messages or []) if isinstance(m, dict) and m.get("role") == "user"]
    for i, m in enumerate(messages or []):
        if not isinstance(m, dict):
            continue
        role = m.get("role")
        text, imgs = _content_text(m.get("content"))
        images += imgs
        if role == "tool" or m.get("tool_calls") or m.get("function_call"):
            tool_msgs += 1
        if role == "user":
            turns += 1
            w = 1.5 if user_idx and i == user_idx[-1] else 0.6
        elif role == "system":
            w = 0.8
        else:
            w = 0.3
        if text:
            srcs.append((text, w, role or "message"))
    return srcs, {"images": images, "tool_messages": tool_msgs, "user_turns": turns}


def estimate_tokens(text):
    if not text:
        return 0
    cjk = sum(1 for ch in text if "\u3040" <= ch <= "\u9fff" or "\uac00" <= ch <= "\ud7af")
    return int((len(text) - cjk) / 4 + cjk / 1.4) + 1


def detect_language(text):
    sample = text[:4000]
    letters = sum(1 for ch in sample if ch.isalpha()) or 1
    for code, rx in SCRIPTS:
        if len(rx.findall(sample)) / letters > 0.2:
            return code
    words = re.findall(r"[a-záéíóúñçàèìòùâêîôûäöüß]+", sample.lower())
    if len(words) < 3:
        return "en"
    scores = {code: sum(1 for w in words if w in sw) / len(words) for code, sw in LANGS.items()}
    en = sum(1 for w in words if w in STOP) / len(words)
    best = max(scores, key=scores.get)
    return best if scores[best] > max(en, 0.12) else "en"


EVIDENCE_CAP = 60.0
# complexity score = sum of these x the features (thresholds 0.3 / 0.6): the difficulty model's expected level, cue
# words, hard-domain terms, requirements, length (per 400 words), the share of hard task types, code
CX_WEIGHTS = {"model": 0.65, "cues": 0.12, "terms": 0.15, "constraints": 0.03, "words": 0.15, "hard": 0.15, "code": 0.05,
              "breadth": 0.03, "easy": -0.12}
CX_EASY_TASKS = ("conversation", "translation", "summarization", "extraction")
# confidence (docs/CHOOSER_REVIEW.md #9): the top posterior sharpened by CONF_TEMP and capped, fitted for calibration on
# tests/triage_eval.py (raw posteriors ran low in the middle: 0.71 when 90 % were right); the bag-of-words model only
# knows English, so a non-English ask keeps NON_ENGLISH_CONF of it
CONF_TEMP, CONF_CAP, NON_ENGLISH_CONF = 0.65, 0.9, 0.8
CX_CONTEXT_CAP = {"words": 400.0, "cues": 1.0, "terms": 1.0, "constraints": 2.0}
CX_LEVELS = (0.22, 0.5)  # low below the first, high from the second (fitted on tests/triage_eval.py)
# how many things the ask asks for: list separators and joining words ("with rooms, reconnection and history")
BREADTH = re.compile(r",|;|\band\b|\bwith\b|\bincluding\b|\bplus\b|\bthen\b", re.I)


def _evidence(srcs, cap=EVIDENCE_CAP):
    """Weighted token counts for [(text, weight, source)], scaled down to `cap` in total so a long conversation
    doesn't drown the prior and the structural signals."""
    weighted = Counter()
    for text, w, _ in srcs:
        for t in tokens(text[:20000]):
            weighted[t] += w
    total = sum(weighted.values())
    if total > cap:
        weighted = Counter({t: v * cap / total for t, v in weighted.items()}) if cap > 0 else Counter()
    return weighted


def _features(text):
    """Complexity inputs measured on one text: length, complexity cues, hard-domain terms, explicit constraints, code."""
    if not text:
        return {"words": 0.0, "cues": 0.0, "terms": 0.0, "constraints": 0.0, "code": 0.0, "breadth": 0.0}
    return {"words": float(len(re.findall(r"\w+", text))), "cues": float(len(COMPLEXITY_CUES.findall(text))),
            "terms": float(len({m.lower() for m in HARD_TERMS.findall(text)})),
            "breadth": float(len(BREADTH.findall(text[:2000]))),
            "constraints": float(len(CONSTRAINTS.findall(text))), "code": 1.0 if SIGNALS[0][1].search(text) else 0.0}


DIFFICULTY_PRIOR, DIFFICULTY_SHRINK = 0.2, 4.0  # with little evidence the estimate stays near "low-ish"


def difficulty(weighted):
    """Expected difficulty in [0, 1] (low 0, medium 0.5, high 1) from the complexity model, for weighted evidence,
    shrunk toward DIFFICULTY_PRIOR by how few of the words the model knows (a few words say little)."""
    known = sum(w for t, w in (weighted or {}).items() if t in CX_MODEL.vocab)
    if not known:
        return DIFFICULTY_PRIOR
    p = _softmax(CX_MODEL.log_scores(weighted))
    e = p["medium"] * 0.5 + p["high"]
    return (known * e + DIFFICULTY_SHRINK * DIFFICULTY_PRIOR) / (known + DIFFICULTY_SHRINK)


def _finish(logits, fired, feats, full, *, tools, conv, response_format, image_boost=1.0, lang_text=None, prior=None,
            prior_weight=0.0, bump=0.0, weighted=None):
    """Shared tail of classify() and classify_call(): probabilities, the dimension mix, complexity, needs, tokens.
    `prior` (task type -> p) is mixed into the posterior at `prior_weight`: the standing instructions' share."""
    if conv["images"] and image_boost > 0:
        logits["image_understanding"] += 4.5 * image_boost
        fired.append({"signal": "images", "reason": "images in the request"})
    if response_format:
        logits["extraction"] += 1.0
        fired.append({"signal": "response_format", "reason": "structured output requested"})
    empty = not full.strip()
    probs = _softmax(logits, temp=1.0 if not empty else 50.0)
    if prior and prior_weight > 0 and not empty:
        probs = {k: (1 - prior_weight) * v + prior_weight * prior.get(k, 0.0) for k, v in probs.items()}
    top = sorted(probs.items(), key=lambda kv: -kv[1])
    mix = {d: 0.0 for d in DIMENSIONS}
    for task_type, p in probs.items():
        for d, w in TASKS[task_type][1].items():
            mix[d] += p * w
    if empty:  # nothing to go on: stay on the broadly covered dimensions rather than spreading mass onto sparse ones
        for d in SPARSE:
            mix[d] = 0.0
    z = sum(mix.values()) or 1
    mix = {d: round(v / z, 3) for d, v in mix.items()}

    n_tok = estimate_tokens(full)
    hard = sum(probs.get(t, 0) for t in CX_HIGH_TASKS)
    easy = sum(probs.get(t, 0) for t in CX_EASY_TASKS)
    diff = difficulty(weighted) if not empty else 0.0
    cscore = min(1.0, CX_WEIGHTS["model"] * diff + CX_WEIGHTS["cues"] * min(feats["cues"], 4)
                 + CX_WEIGHTS["terms"] * min(feats.get("terms", 0.0), 3) + CX_WEIGHTS["constraints"] * min(feats["constraints"], 8)
                 + CX_WEIGHTS["words"] * min(feats["words"] / 400, 1) + CX_WEIGHTS["hard"] * hard
                 + CX_WEIGHTS["code"] * feats["code"] + CX_WEIGHTS["breadth"] * min(feats.get("breadth", 0.0), 5)
                 + CX_WEIGHTS["easy"] * easy + bump)
    cscore = max(0.0, cscore)
    complexity = "low" if cscore < CX_LEVELS[0] else "high" if cscore >= CX_LEVELS[1] else "medium"
    lt = lang_text if lang_text and len(re.findall(r"\w+", lang_text)) >= 3 else full
    lang = detect_language(lt) if lt.strip() else "en"
    sharp = {k: v ** (1 / CONF_TEMP) for k, v in probs.items()}
    conf = min(CONF_CAP, sharp[top[0][0]] / (sum(sharp.values()) or 1)) * (1.0 if lang == "en" else NON_ENGLISH_CONF)
    category = max(mix, key=mix.get)
    out_tokens = {"low": 300, "medium": 800, "high": 2000}[complexity]
    if top[0][0] in ("code_generation", "writing", "creative", "research"):
        out_tokens = int(out_tokens * 1.5)
    if top[0][0] in ("extraction", "translation", "conversation"):
        out_tokens = max(150, out_tokens // 2) if top[0][0] != "translation" else max(out_tokens, int(estimate_tokens(lt) * 1.1))
    names = {f["signal"] for f in fired}
    return {
        "category": category,
        "dimensions": mix,
        "task_types": [{"type": k, "label": TASKS[k][0], "p": round(v, 3)} for k, v in top[:3]],
        "confidence": round(conf, 3) if not empty else 0.0,
        "complexity": complexity,
        "complexity_score": round(cscore, 2),
        "complexity_drivers": {"words": int(round(feats["words"])), "cues": round(feats["cues"], 2),
                               "hard_terms": round(feats.get("terms", 0.0), 2), "constraints": round(feats["constraints"], 2),
                               "code": round(feats["code"], 2), "hard_task_share": round(hard, 3), "difficulty": round(diff, 3)},
        "language": {"code": lang, "name": LANG_NAMES.get(lang, lang)},
        "needs": {"tools": bool(tools) or conv["tool_messages"] > 0, "vision": conv["images"] > 0,
                  "long_context": n_tok > 32000,
                  "structured_output": bool(response_format) or bool(JSON_OUTPUT.search(lang_text or full))},
        "signals": fired,
        "estimated_input_tokens": n_tok,
        "suggested_output_tokens": out_tokens,
        "conversation": {"user_turns": conv["user_turns"], "images": conv["images"], "tool_messages": conv["tool_messages"]},
        "empty": empty,
    }


def classify(prompt=None, messages=None, task=None, tools=None, response_format=None):
    """The triage result for one request (all inputs optional), reading all of it as one text. /v1/rank uses this;
    the Chooser uses classify_call(), which reads the current ask first."""
    srcs, conv = gather(prompt, messages, task)
    full = "\n".join(t for t, _, _ in srcs)
    weighted = _evidence(srcs)
    logits = MODEL.log_scores(weighted) if weighted else {k: 0.0 for k in TASKS}
    fired = []
    for name, rx, boosts, why in SIGNALS:
        if rx.search(full):
            fired.append({"signal": name, "reason": why})
            for task_type, b in boosts.items():
                logits[task_type] += b
    if tools or conv["tool_messages"]:
        logits["agentic"] += 3.0
        fired.append({"signal": "tools", "reason": "tool definitions or tool calls in the request"})
    return _finish(logits, fired, _features(full), full, tools=tools, conv=conv, response_format=response_format,
                   weighted=weighted)


# ── ask-first triage: the current call's ask decides how much the conversation counts ─────────────
# cues that the ask leans on the earlier conversation
REFERS_BACK = re.compile(
    r"\b(above|earlier|previous(?:ly)?|prior|so far|"
    r"you (?:said|mentioned|wrote|suggested|did|just|gave|proposed|showed|made|used|created|tried)|"
    r"your (?:answer|reply|response|code|suggestion|fix|version|output|plan|solution|example|draft|last|idea)|"
    r"(?:last|previous) (?:message|answer|reply|response|one|step|output|version|time|turn)|"
    r"as (?:discussed|mentioned|before|above|requested|agreed)|we (?:discussed|talked|did|were|just|agreed)|"
    r"the (?:same|other|second|first|third|last|next|previous) (?:one|option|approach|step|point|version|file|function|thing|idea|error|test)|"
    r"(?:that|this|these|those) (?:one|ones|code|file|files|function|error|errors|bug|approach|idea|version|change|changes|test|tests|"
    r"output|result|answer|part|step|line|lines|section|query|script|plan|list|draft|issue|problem|case|module|method|class)|"
    r"again|instead|still|as well)\b", re.I)
CONTINUES = re.compile(
    r"^\W*(?:continue|go on|go|keep going|carry on|proceed|go ahead|do it|do that|next|ok(?:ay)?|yes|yep|yeah|no|nope|sure|"
    r"sounds good|perfect|great|thanks|thank you|try again|retry|and|also|now|then|but|so|what about|how about|why|why not|"
    r"what if|same|more|less|shorter|longer|simpler|another|one more|undo|revert|start|begin)\b", re.I)
EDITS_REFERENT = re.compile(
    r"\b(?:fix|change|update|modify|refactor|rewrite|edit|improve|explain|shorten|expand|simplify|undo|revert|test|run|debug|"
    r"optimi[sz]e|clean up|review|document|rename|move|delete|remove|apply|use|keep|translate|summari[sz]e|finish|complete|"
    r"commit|merge|deploy|ship|check|verify|compare|redo|repeat)\s+(?:it|this|that|these|those|them|both|all of (?:it|them))\b", re.I)
DEFINITE_ARTIFACT = re.compile(
    r"\bthe (?:code|function|file|files|script|bug|error|errors|test|tests|class|method|query|output|result|results|issue|problem|"
    r"module|component|loop|page|text|draft|email|doc|document|list|table|plan|repo|project|api|endpoint|config|build|pipeline|"
    r"branch|pr|diff|logs?|trace|stack trace|exception|data|dataset|chart|report|slide|deck|path|variable|schema|migration|"
    r"fix|change|changes|patch|commit|answer|example|step|steps|approach|implementation)\b", re.I)
SHIFTS = re.compile(
    r"\b(?:new (?:question|topic|task|request)|unrelated|different (?:question|topic|task|subject)|separate (?:question|topic|task)|"
    r"quick question|random question|btw|by the way|switching gears|change of (?:topic|subject)|off[- ]topic|"
    r"forget (?:that|the above|about that|everything)|start over|from scratch|fresh start|on another note)\b", re.I)
NEW_THING = re.compile(
    r"^\W*(?:please\s+|can you\s+|could you\s+|would you\s+|i need\s+|i want\s+|help me\s+)?"
    r"(?:write|create|generate|build|make|draft|compose|give me|show me|list|implement|design|set up|plan|outline|tell me|"
    r"what is|what are|what's|who (?:is|was)|when (?:is|was|did)|where is|how (?:do|does|can|to)|define|calculate|compute|"
    r"convert|name)\b.{0,80}?\b(?:a|an|some|any|every|all|\d+)\b", re.I | re.S)
NUMBERED = re.compile(r"\b(?:module|step|option|item|point|section|line|test|case|file|part|phase|question|issue|bug|error)s? #?\d+\b"
                      r"|#\d+\b|\boption [a-d]\b", re.I)
GREETING = re.compile(r"^\W*(?:hi|hey|hello|good (?:morning|afternoon|evening)|yo)\b", re.I)
IDENT = re.compile(r"`([^`\n]{2,80})`|\b([A-Za-z_]\w*_\w+|[a-z]+[A-Z]\w*|[\w-]+\.(?:py|js|ts|tsx|jsx|go|rs|java|kt|rb|php|cs|cpp|"
                   r"c|h|swift|sql|ya?ml|toml|json|sh|md|txt|csv|html|css))\b")
DEP_BASE = 0.2
TURN_WEIGHT = 0.6      # the current turn's tool loop (tool calls and results after the ask): the ask's own work
TURN_COMPLEXITY = 0.3  # tool output is bulky; it informs complexity only a little
CONTEXT_FLOOR = 20.0   # evidence units: the earlier conversation counts up to d x max(the ask's evidence, this floor)
STANDING_WEIGHT = 0.15  # share of the task posterior given to the standing instructions (system prompt, tools on offer)


def context_weight(score):
    """Dependence score -> weight of the earlier conversation relative to the ask (1 = equal weight).
    independent (< 0.25): 0-0.1, so the ask decides; related (0.25-0.6): 0.1-0.7; dependent (>= 0.6): 1."""
    s = max(0.0, min(1.0, score))
    if s < 0.25:
        return round(s * 0.4, 3), "independent"
    if s < 0.6:
        return round(0.1 + (s - 0.25) / 0.35 * 0.6, 3), "related"
    return 1.0, "dependent"


def context_dependence(ask, context_text):
    """How much the ask relies on the earlier conversation. Returns {weight, label, score, reasons}.

    The ask is read first: explicit references back ("the error above", "fix it", "use your version", "continue"),
    identifiers it shares with the conversation and very short follow-ups raise the score; a stated change of topic, a
    request for something new ("write a loop that ...") and an ask that brings its own material lower it."""
    if not (context_text or "").strip():
        return {"weight": 0.0, "label": "no_context", "score": 0.0, "reasons": ["no earlier conversation"]}
    if not (ask or "").strip():
        return {"weight": 1.0, "label": "dependent", "score": 1.0, "reasons": ["no user ask in view: the conversation decides"]}
    ask = ask[:4000]
    s, why = DEP_BASE, []
    words = len(re.findall(r"\w+", ask))
    if SHIFTS.search(ask):
        s -= 0.7
        why.append(f"signals a new topic (\"{SHIFTS.search(ask).group(0)}\")")
    refs = REFERS_BACK.findall(ask)
    if refs:
        s += min(0.8, 0.45 + 0.15 * (len(refs) - 1))
        why.append("refers back (" + ", ".join(f"\"{r.lower()}\"" for r in dict.fromkeys(refs[:3])) + ")")
    m = CONTINUES.match(ask)
    if m:
        s += 0.45
        why.append(f"continues the conversation (\"{m.group(0).strip()}\")")
    m = EDITS_REFERENT.search(ask)
    if m:
        s += 0.45
        why.append(f"acts on something earlier (\"{m.group(0)}\")")
    m = DEFINITE_ARTIFACT.search(ask) or NUMBERED.search(ask)
    if m:
        s += 0.2
        why.append(f"names an existing artifact (\"{m.group(0)}\")")
    if GREETING.match(ask):
        s -= 0.2
        why.append("opens a new exchange")
    ctx_low = context_text.lower()
    idents = {(a or b) for a, b in IDENT.findall(ask)}
    shared = sorted(i for i in idents if i.lower() in ctx_low)
    if shared:
        s += min(0.6, 0.35 + 0.15 * (len(shared) - 1))
        why.append("shares identifiers with the conversation (" + ", ".join(shared[:3]) + ")")
    ask_toks = {t for t in tokens(ask) if "_" not in t and len(t) >= 4}
    if len(ask_toks) >= 3:
        ctx_toks = {t for t in tokens(context_text[-30000:]) if "_" not in t}
        r = len(ask_toks & ctx_toks) / len(ask_toks)
        if r > 0:
            s += 0.25 * r
            if r >= 0.5:
                why.append(f"{round(r * 100)}% of its words appear in the conversation")
    if words <= 3:
        s += 0.4
        why.append("very short follow-up")
    elif words <= 7:
        s += 0.15
    if NEW_THING.match(ask) and words >= 5:
        s -= 0.35
        why.append("asks for something new and self-contained")
    if SIGNALS[0][1].search(ask) or words >= 120:
        s -= 0.25
        why.append("brings its own material")
    s = max(0.0, min(1.0, s))
    weight, label = context_weight(s)
    if not why:
        why.append("no references to the conversation")
    return {"weight": weight, "label": label, "score": round(s, 3), "reasons": why}


def split_call(prompt=None, messages=None):
    """The parts of one model call: the ask (`prompt` when given, else the latest run of user messages), the
    conversation before it, the current turn after it (the assistant's tool calls and the tool results of a tool loop),
    and the system prompt."""
    msgs = [m for m in (messages or []) if isinstance(m, dict)]
    system = [m for m in msgs if m.get("role") in ("system", "developer")]
    convo = [m for m in msgs if m.get("role") not in ("system", "developer")]
    if prompt:
        return {"ask": prompt, "ask_messages": [], "before": convo, "turn": [], "system": system}
    u = max((i for i, m in enumerate(convo) if m.get("role") == "user"), default=None)
    if u is None:
        return {"ask": "", "ask_messages": [], "before": [], "turn": convo, "system": system}
    s = u
    while s > 0 and convo[s - 1].get("role") == "user":
        s -= 1
    ask = "\n".join(_content_text(m.get("content"))[0] for m in convo[s:u + 1]).strip()
    return {"ask": ask, "ask_messages": convo[s:u + 1], "before": convo[:s], "turn": convo[u + 1:], "system": system}


def _texts(msgs, weights):
    out = []
    for m in msgs:
        text, _ = _content_text(m.get("content"))
        if text:
            out.append((text, weights.get(m.get("role"), 0.3), m.get("role") or "message"))
    return out


def _is_tool(m):
    return m.get("role") == "tool" or bool(m.get("tool_calls")) or bool(m.get("function_call"))


_standing_cache = {}


def standing_prior(system_text, tool_names=()):
    """The standing instructions (system prompt, tools on offer) read on their own: a prior over task types.

    They are the same on every call of a session and say what the agent is for, not what this call asks, so they never
    count as conversation (they don't decide the ask's dependence) and they enter the posterior at a fixed share
    (STANDING_WEIGHT) whatever the length of the ask. Cached by content. None when there is nothing standing."""
    system_text = (system_text or "")[:20000]
    key = (system_text, tuple(tool_names))
    hit = _standing_cache.get(key)
    if hit is not None or key in _standing_cache:
        return hit
    if not system_text.strip() and not tool_names:
        _standing_cache[key] = None
        return None
    ev = _evidence([(system_text, 1.0, "system")]) if system_text.strip() else Counter()
    logits = MODEL.log_scores(ev) if ev else {k: 0.0 for k in TASKS}
    for name, rx, boosts, _ in SIGNALS:
        if rx.search(system_text):
            for task_type, b in boosts.items():
                logits[task_type] += b
    if tool_names:
        logits["agentic"] += 1.0
        for t, b in tool_boosts(tool_names, 0.5).items():   # what kind of agent: coding tools, a browser, workplace apps
            logits[t] += b
    probs = _softmax(logits)
    if len(_standing_cache) > 512:
        _standing_cache.clear()
    _standing_cache[key] = probs
    return probs


def _tool_names(tools):
    out = []
    for t in tools or []:
        f = t.get("function", t) if isinstance(t, dict) else {}
        if isinstance(f, dict) and f.get("name"):
            out.append(str(f["name"])[:80])
    return tuple(out)


def classify_call(prompt=None, messages=None, task=None, tools=None, response_format=None):
    """Ask-first triage of one model call in a conversation (the Chooser's classifier).

    The call is read in four parts, each at its own weight:
    1. the ask: `prompt`, else the latest user message(s), plus an explicit `task`, at full weight;
    2. the earlier conversation, at the weight the ask gives it (context_dependence): up to d x max(the ask's
       evidence, CONTEXT_FLOOR), so d = 1 means "as much as the ask" and a short ask can't be drowned out by a
       conversation it doesn't refer to;
    3. the current turn's tool loop (if any), at TURN_WEIGHT;
    4. the standing instructions (system prompt, tools on offer): classified on their own and mixed into the
       posterior at STANDING_WEIGHT. They never decide the dependence, so a first call has no context.
    Task-type evidence, structural signals and the complexity inputs follow these weights; needs (tools, vision, long
    context) still come from the whole request. The result has the same shape as classify(), plus `scope`."""
    _, conv = gather(prompt, messages, task)
    parts = split_call(prompt, messages)
    ask = parts["ask"]
    ask_text = "\n".join(t for t in (task, ask) if t)
    before_text = "\n".join(t for t, _, _ in _texts(parts["before"], {}))
    sys_text = "\n".join(t for t, _, _ in _texts(parts["system"], {}))
    turn_text = "\n".join(t for t, _, _ in _texts(parts["turn"], {}))
    full = "\n".join(t for t in (task, prompt, sys_text, before_text, ask if not prompt else "", turn_text) if t)

    dep = context_dependence(ask, before_text)
    d = dep["weight"]
    turn_tools = sum(1 for m in parts["turn"] if _is_tool(m))
    ctx_tools = sum(1 for m in parts["before"] if _is_tool(m))
    w_turn = TURN_WEIGHT if parts["turn"] else 0.0

    ask_srcs = ([(task, 2.0, "task")] if task else []) + ([(ask, 1.5, "ask")] if ask else [])
    ctx_srcs = _texts(parts["before"], {"user": 0.6, "assistant": 0.3})
    turn_srcs = _texts(parts["turn"], {"user": 0.6})
    ask_ev = _evidence(ask_srcs)
    ask_units = sum(ask_ev.values())
    ctx_cap = min(EVIDENCE_CAP, d * max(ask_units, CONTEXT_FLOOR))
    ctx_ev, turn_ev = _evidence(ctx_srcs, ctx_cap), _evidence(turn_srcs, EVIDENCE_CAP * w_turn)
    units = {"ask": ask_units, "context": sum(ctx_ev.values()), "tool_loop": sum(turn_ev.values())}
    weighted = ask_ev + ctx_ev + turn_ev
    total = sum(weighted.values())
    if total > EVIDENCE_CAP:
        weighted = Counter({t: v * EVIDENCE_CAP / total for t, v in weighted.items()})
    logits = MODEL.log_scores(weighted) if weighted else {k: 0.0 for k in TASKS}

    # structural signals: full strength in the ask, scaled by the scope's weight elsewhere (never the standing part)
    best = {}
    for scope, text, f in (("ask", ask_text, 1.0), ("turn", turn_text, w_turn), ("context", before_text, d)):
        if f <= 0 or not text.strip():
            continue
        for name, rx, boosts, why in SIGNALS:
            if (name not in best or f > best[name][0]) and rx.search(text):
                best[name] = (f, boosts, why, scope)
    fired = []
    for name, (f, boosts, why, scope) in best.items():
        for task_type, b in boosts.items():
            logits[task_type] += b * f
        fired.append({"signal": name, "reason": why, "scope": scope, "weight": round(f, 3)})
    # a tool loop is agentic work; when the tools' kinds are known they say more, so the generic boost halves
    turn_known = bool(tool_kinds(called_tools(parts["turn"])))
    ctx_known = bool(tool_kinds(called_tools(parts["before"])))
    if turn_tools:
        logits["agentic"] += 1.5 if turn_known else 3.0
        fired.append({"signal": "tool_loop", "reason": "the current turn is a tool loop", "scope": "turn", "weight": 1.0})
    elif ctx_tools and d > 0:
        logits["agentic"] += (1.5 if ctx_known else 3.0) * d
        fired.append({"signal": "tools", "reason": "tool calls earlier in the conversation", "scope": "context", "weight": d})
    # which tools were called says what the work is: terminal and patch are coding, a browser is computer use...
    for scope, msgs_, f in (("turn", parts["turn"], 1.0), ("context", parts["before"], d)):
        called = called_tools(msgs_)
        if not called or f <= 0:
            continue
        for task_type, b in tool_boosts(called, f).items():
            logits[task_type] += b
        kinds = tool_kinds(called)
        fired.append({"signal": "tools_called", "scope": scope, "weight": round(f, 3),
                      "reason": "called " + ", ".join(list(dict.fromkeys(called))[:5])
                      + (f" ({', '.join(sorted(kinds))})" if kinds else "")})

    # escalation: the user says the last answer failed, or the tool loop keeps failing (docs/CHOOSER_REVIEW.md, #7)
    retries = 0
    if ask and RETRY.search(ask):
        retries = 1
        for m in reversed([m for m in parts["before"] if m.get("role") == "user"]):
            if not RETRY.search(_content_text(m.get("content"))[0]):
                break
            retries += 1
    failures = sum(1 for m in parts["turn"] if m.get("role") == "tool" and TOOL_FAILURE.search(_content_text(m.get("content"))[0]))
    level = min(2, retries + (1 if failures >= 2 else 0))
    if retries:
        fired.append({"signal": "retry", "scope": "ask", "weight": 1.0,
                      "reason": f"the last answer did not work (\"{RETRY.search(ask).group(0)}\")"
                                + (f", {retries} times in a row" if retries > 1 else "")})
    if failures >= 2:
        fired.append({"signal": "tool_failures", "scope": "turn", "weight": 1.0,
                      "reason": f"{failures} failing tool results in this turn"})

    names = _tool_names(tools)
    n_tools = len(names)
    bump = 0.15 * level + (0.1 if n_tools > MANY_TOOLS[1] else 0.05 if n_tools > MANY_TOOLS[0] else 0.0)
    prior = standing_prior(sys_text, names)
    w_std = STANDING_WEIGHT if prior else 0.0
    if prior:
        top = max(prior, key=prior.get)
        fired.append({"signal": "standing", "reason": f"standing instructions ({'system prompt' if sys_text.strip() else ''}"
                      f"{' + ' if sys_text.strip() and names else ''}{f'{len(names)} tools on offer' if names else ''}) "
                      f"lean {TASKS[top][0].lower()}", "scope": "standing", "weight": w_std})

    fa, fc, ft = _features(ask_text), _features(before_text), _features(turn_text)
    wt = w_turn * TURN_COMPLEXITY / TURN_WEIGHT if w_turn else 0.0
    # the conversation and the tool loop inform the ask's difficulty but cannot max it out on their own: their counts
    # are capped before weighting (a hard session doesn't make "add type hints" hard)
    feats = {k: fa[k] + d * min(fc[k], CX_CONTEXT_CAP[k]) + wt * min(ft[k], CX_CONTEXT_CAP[k])
             for k in ("words", "cues", "terms", "constraints")}
    feats["breadth"] = fa["breadth"]  # what this ask asks for; earlier asks' lists are not this call's scope
    feats["code"] = max(fa["code"], d * fc["code"], wt * ft["code"])
    ask_images = sum(_content_text(m.get("content"))[1] for m in parts["ask_messages"])
    out = _finish(logits, fired, feats, full, tools=tools, conv=conv, response_format=response_format,
                  image_boost=1.0 if ask_images or not conv["images"] else d, lang_text=ask_text, prior=prior,
                  prior_weight=w_std, bump=bump, weighted=weighted)
    out["needs"]["tool_count"] = n_tools
    out["complexity_drivers"].update(escalation=level, tools_on_offer=n_tools)
    out["escalation"] = {"level": level, "retries": retries, "tool_failures": failures}
    ev_total = sum(units.values())
    # how much each part counted: the standing share is fixed; the rest is split by evidence (all to the ask when
    # it has no words the classifier knows, e.g. "thanks!": its signals and the class priors decide)
    share = {k: round((1 - w_std) * v / ev_total, 3) if ev_total else 0.0 for k, v in units.items()}
    if not ev_total:
        share["ask"] = round(1 - w_std, 3)
    share["standing"] = round(w_std, 3)
    out["scope"] = {"mode": "ask_first", "ask_preview": ask[:200], "ask_chars": len(ask),
                    "context_weight": d, "dependence": dep["label"], "dependence_score": dep["score"],
                    "reasons": dep["reasons"], "context_messages": len(parts["before"]),
                    "turn_messages": len(parts["turn"]), "in_tool_loop": bool(turn_tools), "turn_weight": w_turn,
                    "standing": {"system_chars": len(sys_text), "tools": len(names), "weight": w_std,
                                 "lean": max(prior, key=prior.get) if prior else None},
                    "evidence_share": share}
    return out
