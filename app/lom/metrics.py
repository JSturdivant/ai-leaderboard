"""Catalogue of every benchmark/metric the leaderboard can ingest.

Which metrics feed which category, and with what weight, lives in config.json.
"""

AA = "https://artificialanalysis.ai/"
EPOCH = "https://epoch.ai/benchmarks"
ARENA = "https://lmarena.ai/leaderboard"
LIVEBENCH = "https://livebench.ai/"
HF_OPENLLM = "https://huggingface.co/spaces/open-llm-leaderboard/open_llm_leaderboard"
BENCHLM = "https://benchlm.ai/"
VELLUM = "https://www.vellum.ai/llm-leaderboard"
HELM = "https://crfm.stanford.edu/helm/"

METRICS = {
    # --- Artificial Analysis indices: AA's own API when a key is set, else OpenRouter's republication ---
    "aa_intelligence": dict(label="AA Intelligence Index", short="AA Intel", source="aa", unit="index 0-100", url=AA,
        desc="Artificial Analysis composite across knowledge, reasoning, math, coding and agentic evals."),
    "aa_coding": dict(label="AA Coding Index", short="AA Code", source="aa", unit="index 0-100", url=AA,
        desc="Artificial Analysis coding composite (e.g. LiveCodeBench, SciCode, Terminal-Bench)."),
    "aa_agentic": dict(label="AA Agentic Index", short="AA Agent", source="aa", unit="index 0-100", url=AA,
        desc="Artificial Analysis agentic composite (tool use, multi-step tasks)."),
    "design_arena_code": dict(label="Design Arena (code)", short="Design Arena", source="openrouter", unit="Elo", url="https://www.designarena.ai/",
        desc="Human-preference Elo for generated code/UI (Design Arena, 'codecategories'), via OpenRouter."),
    # --- Epoch AI -------------------------------------------------------------------------
    "epoch_eci": dict(label="Epoch Capabilities Index", short="Epoch ECI", source="epoch", unit="ECI", url=EPOCH,
        desc="Epoch's single capability score fitted across many benchmarks."),
    "swe_bench_verified": dict(label="SWE-bench Verified", short="SWE-bench", source="epoch", unit="% resolved", url=EPOCH,
        desc="Real GitHub issues fixed by the model; run by Epoch with a common scaffold."),
    "gpqa_diamond": dict(label="GPQA Diamond", short="GPQA", source="epoch", unit="% correct", url=EPOCH,
        desc="Graduate-level, 'Google-proof' science questions."),
    "hle": dict(label="Humanity's Last Exam", short="HLE", source="epoch", unit="% correct", url=EPOCH,
        desc="Expert-written frontier questions across disciplines."),
    "arc_agi_2": dict(label="ARC-AGI-2", short="ARC-AGI-2", source="epoch", unit="% solved", url=EPOCH,
        desc="Novel abstract-reasoning puzzles that resist memorisation."),
    "frontiermath": dict(label="FrontierMath T1-3", short="FrontierMath", source="epoch", unit="% solved", url=EPOCH,
        desc="Research-level mathematics problems (tiers 1-3, v2)."),
    "aider_polyglot": dict(label="Aider polyglot", short="Aider", source="epoch", unit="% correct", url=EPOCH,
        desc="Multi-language code editing exercises (Aider leaderboard, via Epoch)."),
    "terminal_bench": dict(label="Terminal-Bench 2.0", short="Terminal-Bench", source="epoch", unit="% solved", url=EPOCH,
        desc="Command-line agent tasks. Median across agent harnesses, so a single tuned harness cannot inflate a model."),
    "apex_agents": dict(label="APEX-Agents", short="APEX-Agents", source="epoch", unit="% pass@1", url=EPOCH,
        desc="Long-horizon professional-services agent tasks."),
    "osworld": dict(label="OSWorld", short="OSWorld", source="epoch", unit="% solved", url=EPOCH,
        desc="Autonomous desktop/OS navigation: real computer tasks across apps, scored by execution checks."),
    "livebench": dict(label="LiveBench", short="LiveBench", source="epoch", unit="avg 0-100", url=EPOCH,
        desc="Contamination-resistant tasks refreshed regularly: reasoning, coding, maths, data analysis, language, instruction following."),
    "otis_aime": dict(label="OTIS Mock AIME 2024-25", short="Mock AIME", source="epoch", unit="% correct", url=EPOCH,
        desc="Mock AIME competition problems (Epoch's run of the OTIS set), a proxy for AIME-style multi-step maths."),
    "simpleqa_verified": dict(label="SimpleQA Verified", short="SimpleQA", source="epoch", unit="% correct", url=EPOCH,
        desc="Short factual questions with one verified answer; measures hallucination resistance."),
    "gdpval": dict(label="GDPval", short="GDPval", source="epoch", unit="% win+tie", url=EPOCH,
        desc="Real professional deliverables across occupations, judged against human experts."),
    # --- Arena (LMArena) ------------------------------------------------------------------
    "arena_text": dict(label="Arena text (overall)", short="Arena chat", source="arena", unit="Elo", url=ARENA,
        desc="Blind human preference in open-ended chat (style-controlled)."),
    "arena_coding": dict(label="Arena text: coding", short="Arena code", source="arena", unit="Elo", url=ARENA,
        desc="Arena text votes on coding prompts."),
    "arena_hard_prompts": dict(label="Arena text: hard prompts", short="Arena hard", source="arena", unit="Elo", url=ARENA,
        desc="Arena text votes on the hardest prompts."),
    "arena_instruction_following": dict(label="Arena text: instruction following", short="Arena instr.", source="arena", unit="Elo", url=ARENA,
        desc="Arena text votes on prompts with explicit constraints."),
    "arena_multi_turn": dict(label="Arena text: multi-turn", short="Arena multi-turn", source="arena", unit="Elo", url=ARENA,
        desc="Arena text votes on multi-turn conversations."),
    "arena_webdev": dict(label="Arena WebDev", short="Arena WebDev", source="arena", unit="Elo", url="https://lmarena.ai/leaderboard/webdev",
        desc="Human votes on web apps built by the model."),
    "arena_agent": dict(label="Arena agent", short="Arena agent", source="arena", unit="score", url=ARENA,
        desc="Agent leaderboard from real agentic coding sessions."),
    "arena_vision": dict(label="Arena vision", short="Arena vision", source="arena", unit="Elo", url="https://lmarena.ai/leaderboard/vision",
        desc="Blind human preference on prompts that include images, diagrams and documents (style-controlled)."),
    "arena_factuality": dict(label="Arena text: factuality", short="Arena facts", source="arena", unit="Elo", url=ARENA,
        desc="Arena votes on factual-accuracy prompts, a hallucination-resistance signal."),
    # --- LiveBench 2.0 ----------------------------------------------------------------------
    "livebench_global": dict(label="LiveBench 2.0 overall", short="LiveBench 2.0", source="livebench", unit="score 0-100", url=LIVEBENCH,
        desc="LiveBench 2.0 overall: weighted mean of its suites (long agentic, coding and design count extra)."),
    "livebench_long_agentic": dict(label="LiveBench long agentic", short="LB long agentic", source="livebench", unit="score 0-100", url=LIVEBENCH,
        desc="LiveBench 2.0 long-horizon agent tasks: real work that runs for hours (apps, decks, multi-step jobs)."),
    "livebench_browser": dict(label="LiveBench browser", short="LB browser", source="livebench", unit="score 0-100", url=LIVEBENCH,
        desc="LiveBench 2.0 browser-use tasks driven from screenshots."),
    "livebench_coding": dict(label="LiveBench coding", short="LB coding", source="livebench", unit="score 0-100", url=LIVEBENCH,
        desc="LiveBench 2.0 coding suite: bug fixes and builds checked against tests."),
    "livebench_design": dict(label="LiveBench design", short="LB design", source="livebench", unit="score 0-100", url=LIVEBENCH,
        desc="LiveBench 2.0 design suite: visual artefacts such as apps and decks."),
    "livebench_reasoning": dict(label="LiveBench reasoning", short="LB reasoning", source="livebench", unit="score 0-100", url=LIVEBENCH,
        desc="LiveBench 2.0 reasoning suite, checked against ground truth."),
    "livebench_research": dict(label="LiveBench research", short="LB research", source="livebench", unit="score 0-100", url=LIVEBENCH,
        desc="LiveBench 2.0 open-ended research reports, graded against a rubric."),
    "livebench_data_analysis": dict(label="LiveBench data analysis", short="LB data", source="livebench", unit="score 0-100", url=LIVEBENCH,
        desc="LiveBench 2.0 data-analysis suite on real datasets."),
    # --- Hugging Face Open LLM Leaderboard ------------------------------------------------
    "hf_openllm": dict(label="Open LLM Leaderboard average", short="HF Open LLM", source="hf_openllm", unit="normalised %", url=HF_OPENLLM,
        desc="Hugging Face's standard harness for open-weights models: mean of IFEval, BBH, MATH Lvl 5, GPQA, MuSR, MMLU-Pro."),
    "hf_ifeval": dict(label="Open LLM Leaderboard: IFEval", short="HF IFEval", source="hf_openllm", unit="% strict", url=HF_OPENLLM,
        desc="Verifiable formatting and content instructions, run on Hugging Face's harness."),
    "hf_mmlu_pro": dict(label="Open LLM Leaderboard: MMLU-Pro", short="HF MMLU-Pro", source="hf_openllm", unit="normalised %", url=HF_OPENLLM,
        desc="Ten-option knowledge and reasoning questions, run on Hugging Face's harness."),
    # --- BenchLM (verified scores only) ---------------------------------------------------
    "benchlm_verified": dict(label="BenchLM verified score", short="BenchLM", source="benchlm", unit="score 0-100", url=BENCHLM,
        desc="BenchLM's overall score recomputed from substantiated, independently run results only (no self-reported rows)."),
    "benchlm_coding": dict(label="BenchLM verified: coding", short="BenchLM code", source="benchlm", unit="score 0-100", url=BENCHLM,
        desc="BenchLM's coding category from verified results only."),
    "benchlm_agentic": dict(label="BenchLM verified: agentic", short="BenchLM agent", source="benchlm", unit="score 0-100", url=BENCHLM,
        desc="BenchLM's agentic category from verified results only."),
    "benchlm_reasoning": dict(label="BenchLM verified: reasoning", short="BenchLM reason", source="benchlm", unit="score 0-100", url=BENCHLM,
        desc="BenchLM's reasoning category from verified results only."),
    "benchlm_math": dict(label="BenchLM verified: math", short="BenchLM math", source="benchlm", unit="score 0-100", url=BENCHLM,
        desc="BenchLM's mathematics category from verified results only."),
    "benchlm_knowledge": dict(label="BenchLM verified: knowledge", short="BenchLM know.", source="benchlm", unit="score 0-100", url=BENCHLM,
        desc="BenchLM's knowledge category from verified results only."),
    "benchlm_multimodal": dict(label="BenchLM verified: multimodal", short="BenchLM multimodal", source="benchlm", unit="score 0-100", url=BENCHLM,
        desc="BenchLM's grounded multimodal category (charts, documents, images) from verified results only."),
    "benchlm_if": dict(label="BenchLM verified: instruction following", short="BenchLM IF", source="benchlm", unit="score 0-100", url=BENCHLM,
        desc="BenchLM's instruction-following category from verified results only."),
    # --- Vellum ---------------------------------------------------------------------------
    "vellum_agent_index": dict(label="Vellum Agent Index", short="Vellum agent", source="vellum", unit="index 0-100", url=VELLUM,
        desc="Vellum leaderboard's composite of seven agentic benchmark tracks; ranked only with all seven present."),
    # --- Stanford HELM --------------------------------------------------------------------
    "helm_capabilities": dict(label="HELM Capabilities", short="HELM", source="helm", unit="mean score %", url=HELM,
        desc="Stanford HELM capabilities mean: MMLU-Pro, GPQA, IFEval, WildBench, Omni-MATH, with published prompts and outputs."),
    "helm_safety": dict(label="HELM Safety", short="HELM safety", source="helm", unit="mean score %", url=HELM,
        desc="Stanford HELM safety mean: HarmBench, SimpleSafetyTests, BBQ, Anthropic Red Team, XSTest."),
    "helm_bbq": dict(label="HELM Safety: BBQ (bias)", short="HELM BBQ", source="helm", unit="% correct", url=HELM,
        desc="Question answering that probes reliance on social stereotypes (BBQ), run by HELM."),
}

SOURCE_LABELS = {
    "openrouter": "OpenRouter (incl. Artificial Analysis indices)",
    "aa": "Artificial Analysis (direct API; OpenRouter republication as fallback)",
    "epoch": "Epoch AI Benchmarking Hub",
    "arena": "Arena (LMArena)",
    "livebench": "LiveBench",
    "hf_openllm": "Hugging Face Open LLM Leaderboard",
    "benchlm": "BenchLM (verified scores)",
    "vellum": "Vellum LLM Leaderboard",
    "helm": "Stanford HELM",
}


# Plain-language glossary text for the UI: what the benchmark measures, and its main caveat.
EXPLAIN = {
    "aa_intelligence": (
        "Artificial Analysis's headline score: one number combining many evaluations of knowledge, reasoning, maths, coding and agentic tasks. A good general-ability anchor.",
        "The mix of evaluations behind it changes between index versions. Read from AA's API when a key is configured, otherwise from OpenRouter, which republishes it for only some models."),
    "aa_coding": (
        "Artificial Analysis's coding composite, built from several programming and scientific-coding evaluations.",
        "Covers fewer models than the intelligence index, and the evaluations included change between versions."),
    "aa_agentic": (
        "Artificial Analysis's composite for agentic work: using tools and completing multi-step tasks without help.",
        "The newest of the three AA indices, so many cheaper models don't have it yet."),
    "design_arena_code": (
        "Elo rating from people voting between two AI-generated UI or code outputs on Design Arena (its code categories).",
        "Reflects how good the output looks and works to a human voter, not whether the logic is correct. Low default weight."),
    "epoch_eci": (
        "Epoch AI's Capabilities Index: a statistical model that fits one ability number per model across many benchmarks, so models tested on different sets stay comparable.",
        "A fitted estimate, so it can shift slightly when Epoch adds benchmarks."),
    "swe_bench_verified": (
        "Fix real GitHub issues from popular Python projects. A fix counts only if the project's own tests pass. 'Verified' is the human-checked 500-task subset.",
        "Close to saturated for the best models, depends on the agent scaffold used, and Epoch has run only some models."),
    "gpqa_diamond": (
        "Hard multiple-choice science questions (biology, physics, chemistry) written and checked by experts to be unsearchable. Random guessing scores 25%.",
        "Frontier models are near the ceiling, so it separates mid-tier models better than top ones."),
    "hle": (
        "Humanity's Last Exam: expert-written questions across many fields, built to stay hard after other benchmarks saturated.",
        "Few models are scored, mostly frontier ones, so cheaper models often show no value."),
    "arc_agi_2": (
        "Novel grid puzzles that test learning a new rule from a few examples, designed to resist memorisation.",
        "Results depend on reasoning effort (and cost per task); each model's best result is kept."),
    "frontiermath": (
        "Research-level maths problems with exact answers, kept private by Epoch (tiers 1-3, version 2).",
        "Only strong models are evaluated."),
    "aider_polyglot": (
        "Edit existing code to solve 225 hard Exercism exercises across C++, Go, Java, JavaScript, Python and Rust. The score is the share solved.",
        "Now mostly covers older models, so newer ones often lack it."),
    "terminal_bench": (
        "An AI agent works in a Linux terminal to complete real tasks such as building, debugging and system setup. The score is the share of tasks solved.",
        "Results depend heavily on the agent harness, so the median across harnesses is used rather than the best."),
    "apex_agents": (
        "Long-horizon tasks from professional work (such as finance, consulting and law) that an agent must carry out with tools. Score is pass@1: solved on the first attempt.",
        "A newer benchmark with a smaller set of models."),
    "osworld": (
        "An agent operates a real desktop (browser, office apps, file manager) from screenshots and actions to finish tasks, checked by scripts. The score is the share completed.",
        "Depends on the agent harness and step budget, and only some models are listed; each model's best result is kept."),
    "livebench": (
        "LiveBench: questions drawn from recent sources and refreshed on a schedule so models can't have memorised them, spanning reasoning, coding, maths, data analysis, language and instruction following.",
        "Epoch republishes only some models, and results span several LiveBench versions."),
    "otis_aime": (
        "Mock AIME problems (the OTIS set run by Epoch): short-answer competition maths needing several steps of symbolic reasoning.",
        "A stand-in for the official AIME 2025/2026 papers, which League of Models cannot ingest; near saturation for top reasoning models."),
    "simpleqa_verified": (
        "Short fact-seeking questions, each with one checked answer. Wrong confident answers count against the model, so it rewards knowing what you know.",
        "Tests recall of obscure facts, a narrow slice of hallucination behaviour."),
    "gdpval": (
        "Real work products (reports, plans, spreadsheets, briefs) across many occupations, graded blind against experts. The score is how often the model wins or ties.",
        "Few models are scored, and it measures task quality rather than calibration or fairness."),
    "arena_vision": (
        "Arena vision: people send a prompt with an image, chart or document, compare two anonymous answers and vote.",
        "Preference, not exact-answer accuracy, and fewer models take image input."),
    "arena_factuality": (
        "Arena text votes on prompts where factual accuracy decides the winner, so confident wrong answers lose.",
        "A smaller sample than the overall board, and human voters can't always spot a subtle error."),
    "arena_text": (
        "Arena (LMArena): people compare two anonymous answers to their own prompts and vote. Votes become an Elo-style rating. This is the style-controlled overall board, which discounts answer length and formatting.",
        "Measures what people prefer, which is not always what is most accurate."),
    "arena_coding": (
        "The same Arena text votes, restricted to prompts about coding.",
        "Chat-style coding questions, not whole-repository engineering."),
    "arena_hard_prompts": (
        "Arena text votes restricted to the hardest prompts: complex, specific, multi-part.",
        "A smaller sample than the overall board."),
    "arena_instruction_following": (
        "Arena text votes on prompts with explicit constraints such as format, length or content rules.",
        "A smaller sample than the overall board."),
    "arena_multi_turn": (
        "Arena text votes on conversations with several back-and-forth turns, which is how agent chat really goes.",
        "A smaller sample than the overall board."),
    "arena_webdev": (
        "Arena WebDev: people vote on complete web pages and apps that models build from a prompt.",
        "Judges the visible result, so it favours polished interfaces."),
    "arena_agent": (
        "Arena's agent leaderboard, drawn from real agentic coding sessions rather than a fixed test set.",
        "Few models are listed, and the score is a relative scale, not a percentage."),
    "livebench_global": (
        "LiveBench 2.0's overall score: the weighted mean of its suites. Tasks are refreshed each release so models cannot have trained on them, and outputs are graded against ground truth wherever one exists.",
        "Overlaps the LiveBench suite scores (and Epoch's LiveBench mirror), so it is tracked at weight 0 by default to avoid counting LiveBench twice."),
    "livebench_long_agentic": (
        "LiveBench 2.0 long agentic: the model does real, hours-long work (building apps, producing decks, multi-step jobs) and what it hands back is graded.",
        "Very demanding: smaller models often score near zero, which compresses the low end."),
    "livebench_browser": (
        "LiveBench 2.0 browser use: tasks completed in a web browser from screenshots.",
        "A model without image input scores zero here by design, so it favours vision-capable models."),
    "livebench_coding": (
        "LiveBench 2.0 coding: fix bugs and build working software, checked by tests.",
        "LiveBench lists one row per reasoning-effort setting; the model's best setting is kept."),
    "livebench_design": (
        "LiveBench 2.0 design: produce visual artefacts such as app interfaces and slide decks, graded on the result.",
        "Judges visual output, so it rewards polish as well as correctness."),
    "livebench_reasoning": (
        "LiveBench 2.0 reasoning: hard problems with exact answers, checked against ground truth.",
        "Frontier models cluster near the top, so it separates mid-tier models best."),
    "livebench_research": (
        "LiveBench 2.0 research: write open-ended research reports, graded against a rubric.",
        "Rubric grading is less objective than ground-truth checks, so it carries a lower weight in General Knowledge & Chat."),
    "livebench_data_analysis": (
        "LiveBench 2.0 data analysis: answer questions and transform data from real datasets.",
        "Not weighted by default; available for custom weights."),
    "hf_openllm": (
        "Hugging Face's Open LLM Leaderboard: every open-weights model run on the same harness over IFEval, BBH, MATH level 5, GPQA, MuSR and MMLU-Pro, with scores normalised so random guessing is 0.",
        "Closed to new submissions since 2025, so only older open models have it; matched by exact Hugging Face repository id."),
    "hf_ifeval": (
        "IFEval run on Hugging Face's harness: instructions whose compliance can be checked by code (word counts, formats, keywords).",
        "Open-weights models only, and only those submitted before the leaderboard closed. Not weighted by default."),
    "hf_mmlu_pro": (
        "MMLU-Pro run on Hugging Face's harness: ten-option questions across 14 subjects, harder and less guessable than MMLU.",
        "Open-weights models only, and only those submitted before the leaderboard closed. Not weighted by default."),
    "benchlm_verified": (
        "BenchLM's overall score recomputed from verified results only: benchmark runs substantiated by a leaderboard or independent evaluator, with self-reported and generated numbers left out.",
        "An aggregate of benchmarks that partly appear here already, so tracked at weight 0 by default."),
    "benchlm_coding": (
        "BenchLM's coding category from verified results only (SWE-bench variants, LiveCodeBench, Terminal-Bench and others, as independently reported).",
        "A meta-aggregate that overlaps with direct sources here, so it carries a modest weight."),
    "benchlm_agentic": (
        "BenchLM's agentic category from verified results only (browsing, tool use, terminal and computer-use benchmarks).",
        "A meta-aggregate that overlaps with direct sources here, so it carries a modest weight."),
    "benchlm_reasoning": (
        "BenchLM's reasoning category from verified results only (ARC-AGI, long-context reasoning and similar).",
        "A meta-aggregate that overlaps with direct sources here, so it carries a modest weight."),
    "benchlm_math": (
        "BenchLM's mathematics category from verified results only (competition and research maths, as independently reported).",
        "A meta-aggregate that overlaps with Epoch's maths benchmarks here, so it carries a modest weight."),
    "benchlm_knowledge": (
        "BenchLM's knowledge category from verified results only (expert and general-knowledge question sets).",
        "A meta-aggregate that overlaps with direct sources here, so it carries a modest weight."),
    "benchlm_multimodal": (
        "BenchLM's grounded multimodal category from verified results only: reading charts, PDFs, office documents and images.",
        "Only models that accept images have it; verified coverage is thinner than for text categories."),
    "benchlm_if": (
        "BenchLM's instruction-following category from verified results only.",
        "Fewer models have verified instruction-following results than other categories."),
    "vellum_agent_index": (
        "The Vellum leaderboard's Agent Index: seven agentic tracks (including screenshot-based browsing, terminal work and tool use), each normalised against frozen anchors and weighted. A model is scored only when all seven are published.",
        "Built from published results that Vellum compiles rather than runs itself; a preview methodology that may be revised."),
    "helm_capabilities": (
        "Stanford HELM Capabilities: the mean of MMLU-Pro, GPQA, IFEval, WildBench and Omni-MATH, run by Stanford CRFM with every prompt and output published, which makes it auditable for regulated settings.",
        "HELM evaluates fewer and often older models than the commercial trackers."),
    "helm_safety": (
        "Stanford HELM Safety: the mean of HarmBench, SimpleSafetyTests, BBQ, Anthropic Red Team and XSTest, covering refusal of harmful requests, over-refusal of safe ones and social bias.",
        "A safety signal, not capability; it feeds the Enterprise & Compliance category. HELM covers fewer and older models than the commercial trackers."),
    "helm_bbq": (
        "BBQ run by HELM: questions that test whether a model falls back on social stereotypes when the context is ambiguous.",
        "Measures one kind of bias in English QA only, so it carries half weight in Enterprise & Compliance."),
}
for _key, (_what, _caveat) in EXPLAIN.items():
    METRICS[_key]["explain"] = _what
    METRICS[_key]["caveat"] = _caveat
