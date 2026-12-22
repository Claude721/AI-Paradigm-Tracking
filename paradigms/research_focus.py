"""Pre-research opportunity selection, independent of technical validity.

Uses bounded work queries, free direction context and the existing cheap
qualification call. Queries are shared with deep work, not duplicated.
No signal means watch, not a negative technical judgment or a completed study.
"""
from __future__ import annotations

import copy
import json
import re
import asyncio
import sqlite3
import time
from datetime import timedelta

from database.origin_state import source_signature
from paradigms.models import ORIGIN_EVIDENCE_TYPES, EvidenceType, ParadigmCandidate, nonnegative_number, _evidence_datetime
from paradigms.evidence_association import (countable_evidence, declared_code_interest,
                                           references_origin, repository_catalog)
from paradigms.momentum import momentum_assessment
from paradigms.propagation import certify_diffusion, verified_diffusion
from sources.repository_trial_source import KIND as REPOSITORY_TRIAL, checked as checked_trial
from runtime_clock import research_now, research_days
from sources.direction_signal_source import (context_for_report, investigation_binding, REGISTRY,
                                             selection_registry, topic_origins)

VERSION = "research-focus-v10"

_MEASURE = re.compile(
    r"\d+(?:\.\d+)?\s*(?:\\?%|％|×|[xX]\b|倍|ms\b|seconds?\b|毫秒|tokens?/s|[TGM]FLOPS?\b|GB\b|个百分点|(?:percentage )?points?\b)"
    r"|\bfrom\s+\d+(?:\.\d+)?\s+to\s+\d+(?:\.\d+)?\b", re.I)
_GAIN = re.compile(r"reduc|fewer|speedup|speed.up|faster|improv|increas|outperform|surpass|lower|decreas|"
                   r"gain|falls?|rises?|boost|cut[s ]|less\b|saving|points? higher than|提升|降低|加速|节省|超过|下降|提高", re.I)
_BASE = re.compile(r"baseline|against|compar|over\b|versus|\bvs\.?|than\b|from\s+\d|基线|相比|相较|对比|从\d", re.I)


def comparison_lead(text):
    """Scheduling only. No benefit receipt without a second check of verbatim spans."""
    return bool(_MEASURE.search(text) and _GAIN.search(text) and _BASE.search(text))


_BEFORE_AFTER = re.compile(
    r"\b(?P<verb>improv(?:e[ds]?|ing)|increas(?:e[ds]?|ing)|boost(?:s|ed)?|rais(?:e[ds]?|ing)|"
    r"reduc(?:e[ds]?|ing)|cuts?|lower(?:s|ed)?)\s+"
    r"(?:(?:the|average|mean|overall|normalized|task|top-1|policy|inference|end-to-end|peak|test|"
    r"answer|answered|balanced|held-out|placement|proof|[\w-]+'s)\s+){0,5}"
    r"(?P<metric>accuracy|precision|recall|throughput|success rate|score|latency|cost|memory usage|error rate)"
    r"\s+from\s+(?P<before>\d+(?:\.\d+)?)(?:\s*(?P<unit>\\?%|ms|s|seconds?|GB|points?))?"
    r"\s+to\s+(?P<after>\d+(?:\.\d+)?)(?:\s*(?P<end>\\?%|ms|s|seconds?|GB|points?))?"
    r"(?![\w%\\]|\.\d)", re.I)


def _executed_change(sentence, method):
    """Require ownership, an explicit baseline, matching units and a real gain."""
    if re.search(r"\b(?:prior|previous|future|existing|simulated example|hypothesize|predicted|target of|"
                 r"plan|hope|could|can|should|designed to|aims? to|would|expected)\b", sentence, re.I):
        return False
    for change in _BEFORE_AFTER.finditer(sentence):
        subject = sentence[:change.start()].rstrip()
        named = re.search(r"\b([A-Z][\w-]{2,})$", subject)
        if not (re.search(r"\b(?:we|(?:our|the proposed) (?:[\w-]+ ){0,3}"
                          r"(?:method|approach|model|system|framework|mechanism))$", subject, re.I)
                or (change["verb"].endswith("ing") and re.search(
                    r"\b(?:experiments?|ablations?)\b.{0,100}\b(?:show|demonstrate)s?\b.{0,140},$", subject, re.I))
                or (named and re.search(r"\b" + re.escape(named[1]) + r"\b", method))):
            continue
        if change["unit"] and change["unit"] != change["end"]:
            continue
        lower = change["metric"].lower() in {"latency", "cost", "memory usage", "error rate"}
        reducing = change["verb"].lower().startswith(("reduc", "cut", "lower"))
        a, b = float(change["before"]), float(change["after"])
        if lower == reducing and (b < a if lower else b > a):
            return True
    return False


_PAIRED_RESULT = re.compile(
    r"\b(?:our (?:method|system|approach|model|mechanism)|we) "
    r"(?:achieve[ds]?|reach(?:es|ed)?|obtain(?:s|ed)?|record(?:s|ed)?) "
    r"(?P<value>\d+(?:\.\d+)?)\s*(?P<unit>\\?%|ms|seconds?|GB|tokens/s) "
    r"(?P<metric>accuracy|precision|recall|success rate|error rate|latency|memory usage|throughput)"
    r",? (?:versus|vs\.?|compared (?:to|with)|against) "
    r"(?P<base>\d+(?:\.\d+)?)\s*(?P<base_unit>\\?%|ms|seconds?|GB|tokens/s)"
    r"(?: (?P<base_metric>accuracy|precision|recall|success rate|error rate|latency|memory usage|throughput))?"
    r" (?:for|with|using) (?:the |a )?(?:[\w-]+ ){0,3}baseline[.!]?$", re.I)


def _paired_result(sentence):
    """An executed head-to-head result need not contain a promotional gain verb."""
    match = _PAIRED_RESULT.search(sentence.strip())
    if (not match or not _TEST.search(sentence[:match.start()])
            or re.search(r"\b(?:plan\w*|prior|previous|future|target|predict\w*|estimat\w*|"
                         r"hypothes\w*|should|can|simulated example|different|unmatched|other)\b", sentence, re.I)):
        return False
    metric = match["metric"].casefold()
    if match["base_metric"] and metric != match["base_metric"].casefold():
        return False
    units = {"latency": {"ms", "second", "seconds"}, "memory usage": {"GB"},
             "throughput": {"tokens/s"}}.get(metric, {"%", "\\%"})
    if match["unit"] != match["base_unit"] or match["unit"] not in units:
        return False
    value, baseline = float(match["value"]), float(match["base"])
    if match["unit"].endswith("%") and max(value, baseline) > 100:
        return False
    return value < baseline if metric in _MINIMIZE else value > baseline


def _ablation_change(sentence, method):
    """Removing a named intervention must measurably worsen the same metric."""
    if re.search(r"\b(?:plan\w*|prior|previous|future|target|should|can|predic\w*|"
                 r"estimate\w*|assum\w*|hypothes\w*|simulated example)\b", sentence, re.I):
        return False
    for change in _BEFORE_AFTER.finditer(sentence):
        removed = re.search(r"\b(?:removing|disabling|ablating) (?:our|the) "
                            r"([\w-]+(?: [\w-]+){0,5})\s*$", sentence[:change.start()], re.I)
        if not removed or not re.search(r"(?<![\w-])" + re.escape(removed[1]) + r"(?![\w-])", method, re.I):
            continue
        metric = change["metric"].lower()
        units = {"latency": {"ms", "s", "seconds"}, "memory usage": {"GB"},
                 "throughput": {"tokens/s"}}.get(metric, {"%", "\\%"})
        if change["unit"] != change["end"] or change["end"] not in units:
            continue
        a, b = float(change["before"]), float(change["after"])
        if change["unit"].endswith("%") and max(a, b) > 100:
            continue
        lower = metric in {"latency", "cost", "memory usage", "error rate"}
        if lower and b > a and change["verb"].lower().startswith(("increas", "rais")):
            return True
        if not lower and b < a and change["verb"].lower().startswith(("reduc", "lower")):
            return True
    return False


# An owned result needs a named subject, a metric, a directional contrast
# and either a concrete magnitude, counted trials or a bounded experiment.
_METRIC = re.compile(r"\b(accuracy|acc|precision|recall|R@\d+|F1|correctness|success rates?|throughput|"
                     r"error(?: rate)?|latency|cost|memory usage)\b", re.I)
_MINIMIZE = {"error", "error rate", "latency", "cost", "memory usage"}
_SUBJECT = re.compile(r"(?<![\w-])(?P<name>[A-Z][\w-]{2,}(?: [A-Z][\w-]+){0,3})"
                      r"(?:['’]s | (?:strongly |significantly |consistently )?"
                      r"(?:is|was|reaches|achieves|scores|improves|reduces|outperforms|surpasses|beats)\b)")
_TEST = re.compile(r"\b(?:(?:figure|table) \d+|benchmarks?|evaluations?|experiments?|test sets?|ablations?)\b", re.I)
_CONTROL = re.compile(r"\b(?:baselines?|models?|arms|methods|systems|approaches|competitors|classifiers)\b", re.I)
_MARGIN = re.compile(r"(?<![\d.-])(\d+(?:\.\d+)?)\s*(?:percentage points?|pp|\\?%)\s+"
                     r"(higher than|lower than|ahead of|over|compared (?:with|to)|versus)\b", re.I)
_COUNTS = re.compile(r"\b(higher|lower) than (?:the )?([A-Z][\w-]{2,})['’]s (?:in|on) "
                     r"(\d{1,6}(?: and \d{1,6})?) (?:out )?of (\d{1,6}) "
                     r"(?:conditions|trials|tests|tasks|datasets|benchmarks)\b")


def _relative_trial(sentence, method, title=""):
    if (not _METRIC.search(sentence) or re.search(
            r"\b(?:planned|hypothes\w+|forecast\w*|targeting|estimated|predicted|aims?|should|can|future|"
            r"previously|hypothetical|neither|never|without (?:improving|reducing))\b",
            sentence, re.I)):
        return False
    for subject in _SUBJECT.finditer(sentence):
        name = subject["name"]
        token = r"(?<![\w-])" + re.escape(name) + r"(?![\w-])"
        if not re.search(token, method) or (title and not re.search(token, title)):
            continue
        claim = sentence[subject.start():]
        metric = _METRIC.search(claim)
        if not metric:
            # Inverted subject, e.g. "the accuracy of our model is ..."
            metric = re.search(_METRIC.pattern + r"\s+of (?:full |our |the )?$", sentence[:subject.start()], re.I)
        if not metric:
            continue
        lower = metric[1].casefold() in _MINIMIZE
        margin = _MARGIN.search(claim)
        if (margin and 0 < float(margin[1]) <= 100 and _CONTROL.search(claim[margin.end():])
                and not re.search(token, claim[margin.end():])):
            direction = margin[2].casefold()
            if direction in {"higher than", "lower than", "ahead of"}:
                return lower == (direction == "lower than")
            if re.search(r"\breduces\b" if lower else r"\bimproves\b", claim[:margin.start()], re.I):
                return True
        counts = _COUNTS.search(claim)
        if counts and counts[2] != name and (counts[1] == "lower") == lower:
            return all(0 < int(n) <= int(counts[4]) for n in counts[3].split(" and "))
        # Qualitative comparisons need an explicit experiment and control group.
        contrast = re.search(r"\b(?:outperforms?|surpasses?|beats?|ahead of|beating)\b", claim)
        if (contrast and _TEST.search(sentence) and _CONTROL.search(claim[contrast.end():])
                and not re.search(r"\b(?:higher|lower|worse|fails?)\b", claim)
                and (_MEASURE.search(claim) or re.search(r"\b(?:figure|table) \d+|\d+(?:\.\d+)?\s+R@\d+", sentence, re.I))):
            return True
    return False


def proposed_method(text, *, article=False):
    """Locate a claim for scheduling. This does not validate a result."""
    method = re.search(r"\bwe (?:introduce|propose|develop|present|design) [^.!?\n]{10,200}"
                       r"|(?:我们|本文)(?:提出|设计|引入)[^。！？\n]{6,120}", text[:2400], re.I)
    if not method and article:
        method = re.search(r"\bwe(?:['’]re | are | )releas(?:ing|e) [^.!?\n]{10,200}", text[:1200], re.I)
    if not method and not article:
        method = re.search(r"\bthis (?:paper|report) (?:[^.!?\n]{1,100}\. It )?(?:introduces|proposes|presents|develops) [^.!?\n]{10,180}",
                           text[:2400], re.I)
    return method


def trial_lead(origin):
    """A traceable executed comparison can merit reading without a headline number.

    Not a quantitative benefit, external validation, event or technical verdict.
    Match the proposed intervention and an actual test within the same source.
    """
    article = origin.evidence_type in {EvidenceType.CONCEPT_ESSAY, EvidenceType.TECHNICAL_BLOG}
    if article:
        from .work_identity import publisher_proof
        if not publisher_proof(origin):
            return {}
    elif origin.evidence_type != EvidenceType.PRIMARY_PAPER:
        return {}
    # This is already-discovered source text. No document fetch or model
    # request is needed to locate a result near the end of an abstract.
    text = origin.summary[:16000]
    method = proposed_method(text, article=article)
    if not method:
        return {}
    for sentence in re.split(r"(?<=[.!?])\s+|[。！？\n]", text[method.start():]):
        if len(sentence) > 500:
            continue
        if re.search(r"\b(?:may|could|might|would|will|not|no|aim|expect\w*|potential\w*|projected|hypothetical)\b"
                     r"|预计|可能|有望|未能|没有", sentence, re.I):
            continue
        if article:
            if (not origin.title or not _relative_trial(sentence, method.group(), origin.title)
                    or re.search(r"\b(?:planned|projected|previous|prior|expected|hypothetical)\b", sentence, re.I)):
                continue
        elif re.search(r"\b(?:removing|disabling|ablating)\b", sentence, re.I) and re.search(
                r"\bablations?\b", sentence, re.I):
            if not _ablation_change(sentence, method.group()):
                continue
        elif not (_paired_result(sentence) or _executed_change(sentence, method.group())
                  or _relative_trial(sentence, method.group()) or (
                re.search(r"\b(?:we|our (?:[\w-]+ ){0,3}(?:method|model|approach|system|framework))\s+"
                          r"(?:achieve|show|demonstrate|outperform|surpass|yield|reduce|improve)s?\b"
                          r"|(?:我们|本方法|本文|所提方法).{0,15}(?:实现|优于|降低|提升|提高)", sentence, re.I)
                and not re.search(r"\b(?:than|outperforms?|surpasses?) (?:our|the proposed)\b", sentence, re.I)
                and re.search(r"\b(?:benchmarks?|experiments?|evaluations?|empirical(?:ly)?)\b|实验|测评|基准测试", sentence, re.I)
                and re.search(r"\b(?:achieves?|shows?|demonstrates?|outperforms?|surpasses?|yields?|reduces?|improves?)\b"
                      r"|表明|显示|实现|优于", sentence, re.I)
                and re.search(r"\b(?:latency|throughput|accuracy|memory|efficiency|cost|precision|recall|speed)\b"
                              r"|延迟|吞吐|准确率|显存|成本|精度", sentence, re.I)
                and re.search(r"\b(?:lower|less|reduc\w*)\s+(?:[\w-]+\s+){0,3}(?:latency|memory|cost)\b"
                              r"|\b(?:higher|improve\w*|better|faster)\s+(?:[\w-]+\s+){0,3}"
                              r"(?:throughput|accuracy|efficiency|precision|recall|speed)\b"
                              r"|\b(?:outperforms?|surpasses?)\b|(?:更低|降低).{0,6}(?:延迟|显存|成本)"
                              r"|(?:更高|提升|提高).{0,6}(?:吞吐|准确率|精度)|优于", sentence, re.I)
                and re.search(r"\b(?:than|versus|against|compared (?:to|with)|outperforms?|surpasses?)\s+[\w-]{3,}"
                              r"|(?:相比|相较|优于).{3,}", sentence, re.I))):
            continue
        return {"kind": "author_reported_trial_lead", "method_quote": method.group(),
                "result_quote": sentence, "source_revision": source_signature(origin),
                "boundary": "作者报告已执行的指标对照，仅用于选材，未核验收益幅度、独立承接或时效"}
    return {}


def eligibility_excerpt(origin, *, limit=2400):
    """Keep both exact spans visible within the caller's existing input budget."""
    text = origin.summary
    if len(text) <= limit:
        return text
    trial = trial_lead(origin)
    if not trial:
        return text[:limit]
    method = text.index(trial["method_quote"])
    result = text.index(trial["result_quote"], method)
    split = "\n[…]\n"
    # Prefer a continuous passage if the problem, method and result fit.
    end = result + len(trial["result_quote"])
    if end <= limit:
        return text[:limit]
    if end - method <= limit - len(split):
        return split + text[end - limit + len(split):end]
    # Keep the method even when a long introduction precedes it. The
    # omission marker is also a hard boundary for model quote checks.
    room = min(850, limit // 2)
    width = limit - len(split) - room
    start = max(0, method + len(trial["method_quote"]) + 100 - width)
    head = (split + text[start + len(split):start + width]) if start else text[:width]
    left = max(start + width, result - min(130, room - len(trial["result_quote"])))
    return head + split + text[left:left + room]


def benefit_receipt(value, origin):
    """A model's benefit classification needs literal, quantitative source text.

    This is an author-reported comparison, not independently verified efficacy.
    Missing/malformed benefit data never invalidates the technical prefilter.
    """
    if not isinstance(value, dict) or value.get("kind") != "measured_comparison":
        return {}
    baseline, result = value.get("baseline_quote"), value.get("result_quote")
    text = eligibility_excerpt(origin)
    if (not isinstance(baseline, str) or not isinstance(result, str)
            or not 8 <= len(baseline) <= 300 or not 8 <= len(result) <= 300
            or baseline == result or not any(baseline in part and result in part for part in text.split("\n[…]\n"))
            or not _MEASURE.search(result)
            or not comparison_lead(baseline + " " + result)
            or re.search(r"\b(?:forecasted|projected|hypothetical|expected to|may achieve)\b|预计|有望", result, re.I)):
        return {}
    return {"kind": "author_reported_measured_comparison", "baseline_quote": baseline,
            "result_quote": result, "url": origin.url,
            "source_revision": source_signature(origin),
            "boundary": "摘要声称的可定位收益对照，尚待深挖验证，不是独立验证或生产收益保证"}


def probe(origin):
    # Selection can precede observe_origins. Use its exact source signature
    # on the copy so later event matching does not depend on ingestion order.
    source = copy.deepcopy(origin)
    source.source_revision = origin.source_revision or source_signature(origin)
    return ParadigmCandidate(key="focus-" + origin.fingerprint, name=origin.title,
        thesis="", problem_shift="", mechanism="", why_now="", evidence=[source])


def assessed_benefit(origin, analyzer):
    """Consume an exact, validated comparison; never turn a probe into an external action."""
    benefit = getattr(analyzer, "origin_benefits", {}).get(origin.fingerprint)
    if not benefit or benefit.get("source_revision") != source_signature(origin):
        return False
    receipt = assess(probe(origin), benefit=benefit, origin=origin)
    if receipt_current(origin):
        receipt["source_health"] = origin.raw["research_focus"].get("source_health", {})
        receipt["preflight_status"] = origin.raw["research_focus"].get("preflight_status", {})
        receipt["read_event_leads"] = origin.raw["research_focus"].get("read_event_leads", [])
    else:
        receipt["source_health"] = {"community_preflight": "not_executed"}
    origin.raw["research_focus"] = receipt
    from research_archive import review_archive
    review_archive.judgment("research_focus", {"origins": [origin]}, receipt)
    return receipt["decision"] == "research"


def receipt_current(origin):
    value = origin.raw.get("research_focus", {})
    return (isinstance(value, dict) and value.get("version") == VERSION
            and all(row == checked_trial(origin).get("basis") for row in (value.get("basis") or [])
                    if isinstance(row, dict) and row.get("kind") == REPOSITORY_TRIAL)
            and ("investigation_binding" not in value or value["investigation_binding"] == investigation_binding(origin))
            and value.get("selection_policy") == json.loads(REGISTRY.read_text(encoding="utf-8"))["version"]
            and value.get("source_revision") == source_signature(origin)
            and value.get("reference_time") == research_now().isoformat()
            and value.get("window_days") == research_days())


def admitted(candidate):
    """No receipt is legacy/unknown, not an implicit current admission."""
    return any(receipt_current(item) and item.raw["research_focus"].get("decision") == "research"
               for item in candidate.evidence if item.evidence_type in ORIGIN_EVIDENCE_TYPES
               and countable_evidence(candidate, item))


def assess(provisional, *, benefit=None, source_health=None, origin=None, supporting=(), investigations=None):
    origin = origin or next(item for item in provisional.evidence if item.evidence_type in ORIGIN_EVIDENCE_TYPES
                            and countable_evidence(provisional, item))
    policy = json.loads(REGISTRY.read_text(encoding="utf-8"))["research_selection"]
    basis = []
    certify_diffusion(provisional)
    ledger = momentum_assessment(provisional, record_limit=1000, origin=origin)
    scope = copy.copy(provisional)
    scope.evidence = [origin]
    current = []
    cutoff = research_now() - timedelta(days=research_days())
    # A project-name hit is never proof of same-work diffusion. Corroborated
    # coverage can buy a review, not an event date or point of technical merit.
    from .work_identity import alias_reason, declared
    from .propagation import _direct_post
    if declared(origin)[1]:
        leads = {signal.raw["feed_url"]: signal.url for signal in supporting
                 if signal.source == "publisher-news-feed" and _direct_post(signal)
                 and (when := _evidence_datetime(signal.published_at)) and cutoff <= when <= research_now()
                 and alias_reason(origin, signal.title) == "project_name_lead"}
        if len(leads) >= 2:
            basis.append({"kind": "corroborated_project_leads", "urls": sorted(leads.values()),
                          "scope": "两个媒体入口命中原点声明的项目别名；仅触发复核，非技术承接或时效凭据"})
    for record in ledger["records"]:
        date = _evidence_datetime(record["published_at"])
        if date and cutoff <= date <= research_now():
            current.append(record)
    for record in current:
        metrics = record["metrics"]
        if record["source"] in {"publisher-news-feed", "read-web-article"} and record["kind"] == "public_attention":
            basis.append({"kind": "work_bound_news", "url": record["url"],
                          "scope": "核验到媒体标题和时间，不证明独立复现或技术认可"})
        if record["kind"] == "external_action":
            basis.append({"kind": "external_action", "url": record["url"]})
        elif record["kind"] in {"public_attention", "publisher_exposure"} and max(
                (nonnegative_number(metrics.get(key)) for key in
                 ("score", "upvotes", "comments", "likes", "retweets", "reposts", "replies")), default=0) >= policy["attention_metric_min"]:
            basis.append({"kind": "measured_attention", "url": record["url"], "metrics": metrics})
    public = [record for record in current if record["kind"] == "public_attention"]
    actors = {actor.strip().casefold() for record in public for actor in record["actors"] if actor.strip()}
    if len(public) >= policy["public_posts_min"] and len(actors) >= policy["public_posts_min"]:
        basis.append({"kind": "multiple_public_posts", "urls": [record["url"] for record in public]})
    for item in provisional.evidence:
        date = _evidence_datetime(item.published_at)
        if (item.evidence_type == EvidenceType.ORIGINAL_IMPLEMENTATION and item.fingerprint == origin.fingerprint
                and item.source == "official-repository-release" and countable_evidence(provisional, item)
                and not repository_catalog(item.summary)
                and (nonnegative_number(item.metrics.get("stars")) >= policy["repository_stars_min"]
                     or nonnegative_number(item.metrics.get("forks")) >= policy["repository_forks_min"])):
            basis.append({"kind": "original_implementation_interest", "url": item.url,
                          "scope": "官方原生实现的关注，不代表独立复现"})
        if (item.source == "huggingface-papers" and item.evidence_type == EvidenceType.COMMUNITY_DISCUSSION
                and references_origin(scope, item) and countable_evidence(scope, item)
                and date and cutoff <= date <= research_now()
                and max(nonnegative_number(item.metrics.get("upvotes")), nonnegative_number(item.metrics.get("comments")))
                    >= policy["attention_metric_min"]):
            basis.append({"kind": "paper_platform_attention", "url": item.url,
                "metrics": {key: item.metrics[key] for key in ("upvotes", "comments") if key in item.metrics},
                "scope": "平台收藏/评论，不是独立技术验证；同步收录本身不算势能"})
    # A folded daily-paper entry can retain its counters even when the
    # companion post did not survive the support join. Never sum both views.
    from .paper_author_gate import _work_keys
    if (origin.evidence_type == EvidenceType.PRIMARY_PAPER and origin.raw.get("hf_featured_at")
            and countable_evidence(provisional, origin)):
        work = _work_keys(origin).get("arxiv")
        url = "https://huggingface.co/papers/" + (work or "")
        date = _evidence_datetime(origin.raw["hf_featured_at"])
        counters = {key: origin.metrics[key] for key in ("upvotes", "num_comments")
                    if type(origin.metrics.get(key)) is int and origin.metrics[key] >= 0
                    and origin.raw.get(key) == origin.metrics[key]}
        if (work and origin.raw.get("discovery_url") == url and date and cutoff <= date <= research_now()
                and (origin.source == "huggingface-papers" or "huggingface-papers" in (origin.raw.get("also_seen_on") or []))
                and max(counters.values(), default=0) >= policy["attention_metric_min"]
                and not any(b.get("url") == url and b["kind"] == "paper_platform_attention" for b in basis)):
            basis.append({"kind": "paper_platform_attention", "url": url, "metrics": counters,
                          "scope": "同工作收录时的平台互动快照，非本周增量、独立讨论或复现"})
    # Official code activity is useful, but mere existence/brand is not interest.
    for record in ledger["records"]:
        if record["kind"] in {"publisher_activity", "external_action"} and (
                nonnegative_number(record["metrics"].get("stars")) >= policy["repository_stars_min"]
                or nonnegative_number(record["metrics"].get("forks")) >= policy["repository_forks_min"]):
            basis.append({"kind": "repository_interest", "url": record["url"], "metrics": record["metrics"]})
    # A two-way reference can qualify the project for reading without
    # reclassifying a search result as an official or independent implementation.
    for item in provisional.evidence:
        if (item.source != "github" or not countable_evidence(provisional, item)
                or not declared_code_interest(origin, item)
                or any(b.get("url") == item.url and b["kind"] == "repository_interest" for b in basis)):
            continue
        counters = {k: item.metrics[k] for k in ("stars", "forks")
                    if type(item.metrics.get(k)) is int and item.metrics[k] >= 0}
        if (counters.get("stars", 0) >= policy["repository_stars_min"]
                or counters.get("forks", 0) >= policy["repository_forks_min"]):
            basis.append({"kind": "repository_interest", "url": item.url, "metrics": counters,
                          "association": "reciprocal_code_reference",
                          "scope": "论文声明代码地址，仓库回指论文。计数仅属整个项目，不证明本篇增量、采用或复现"})
    direction = context_for_report(provisional, origin=origin, investigations=investigations)
    sampled = {}
    for topic in direction.get("topics", []):
        if topic.get("selection_scope") != "specific_direction":
            continue  # Generic AI-domain financing cannot admit every paper.
        activity = topic.get("paper_activity", {})
        growing = (activity.get("status") == "complete" and type(activity.get("current_count")) is int
                   and type(activity.get("previous_count")) is int
                   and activity["current_count"] - activity["previous_count"] >= policy["paper_absolute_increase_min"]
                   and activity["current_count"] >= max(activity["previous_count"] * policy["paper_ratio_min"], policy["paper_absolute_increase_min"]))
        # Corroboration across resource/activity dimensions, not one broad job.
        dimensions = [kind for kind in ("media", "jobs") if topic.get(kind)]
        if growing:
            dimensions.append("paper_activity")
        if len(dimensions) >= policy["direction_dimensions_min"]:
            if topic.get("topic_id", "").startswith("sample_"):
                sampled["investigation_binding"] = investigation_binding(origin)
            basis.append({"kind": "direction_resource_activity", "topic": topic["topic"],
                "dimensions": dimensions, "scope": "方向级筛选线索，不是本工作受到关注或机制获验证",
                "urls": [x["url"] for kind in ("media", "jobs") for x in topic.get(kind, [])]
                    + ([activity["url"]] if growing else [])})
    if benefit and benefit.get("source_revision") == source_signature(origin):
        basis.append(benefit)
    elif trial := trial_lead(origin):
        basis.append(trial)
    repository = checked_trial(origin)
    if repository.get("status") == "measured":
        basis.append(repository["basis"])
    decision = "research" if basis else "watch"
    # Record coverage separately from actual attention. Never store posts,
    # search strings or exception bodies in the selection ledger.
    status = {key: row["status"] for key, row in provisional.community_search_receipts.items()
              if isinstance(row, dict) and isinstance(row.get("status"), str)}
    if repository:
        status["repository_trial"] = repository["status"]
    if (source_health or {}).get("community_preflight") == "not_executed":
        status["community_preflight"] = "not_executed"
    for topic in direction.get("topics", []):
        if topic.get("selection_scope") == "specific_direction":
            status["arxiv:" + topic.get("topic_id", "unknown")] = topic.get("paper_activity", {}).get("status", "unknown")
    # An article discovered in preflight arrives *after* the history scan.
    # Keep a scheduling token only, never article text or a publication pass.
    import hashlib
    from .propagation import event_signature
    from .evidence_association import support_revision
    read_events = []
    for item in provisional.evidence:
        if item.source != "read-web-article" or item.raw.get("indexed_discovery_only"):
            continue
        receipt = item.raw.get("secondary_read_receipt") or {}
        date = _evidence_datetime(item.published_at)
        if (isinstance(receipt, dict) and isinstance(receipt.get("origins"), dict)
                and date and cutoff <= date <= research_now() and countable_evidence(provisional, item)
                and receipt.get("body_sha256") == hashlib.sha256(item.summary.encode()).hexdigest()
                and receipt.get("route_key") == provisional.key and receipt.get("url") == item.url
                and receipt.get("origins", {}).get(origin.fingerprint) == support_revision(origin)):
            read_events.append({"event": event_signature(item), "published_at": date.isoformat()})
    return {"version": VERSION, "selection_policy": json.loads(REGISTRY.read_text(encoding="utf-8"))["version"], **sampled,
        "read_event_leads": read_events,
        "preflight_status": status,
        "source_revision": source_signature(origin),
        "reference_time": research_now().isoformat(), "window_days": research_days(),
        "decision": decision, "basis": basis,
        "source_health": {**direction.get("source_health", {}), **(source_health or {})},
        "reason": "已有可核验关注/投入或可定位收益对照，进入技术研究" if basis
            else "本轮尚无足够关注/投入或可定位收益对照；保留观察，非技术淘汰；缺失/异常不等于没有势能"}


def _investigations(candidates, sample, registry):
    """Rebind the current campaign's terms to each retained, verified input version."""
    from .paper_history import phrases
    if (not sample or sample.get("reference_time") != research_now().isoformat()
            or sample.get("window_days") != research_days() or sample.get("registry") != registry["version"]):
        return {}
    terms = set(sample.get("investigation_topics", ()))
    if not terms:
        return {}
    investigations = {}
    for candidate in candidates:
        for item in candidate.evidence:
            try:
                if item.evidence_type != EvidenceType.PRIMARY_PAPER or not countable_evidence(candidate, item):
                    continue
                for term in terms.intersection(phrases(item.title, item.summary)):
                    investigations.setdefault(term, set()).add(investigation_binding(item))
            except (TypeError, ValueError, KeyError, AttributeError):
                continue
    return investigations


async def assess_candidates(candidates, supporting, *, enricher, analyzer, deadline, stats, query_keys=None,
                            sampled_terms=None):
    """Use actual route identities and retained evidence, isolating bad peers.

    This phase only decides opportunity. No final Rubric or completion receipt
    is manufactured when a query, candidate, or assessment is incomplete.
    """
    from research_archive import review_archive
    from run_audit import run_audit
    from paradigms.async_utils import gather_scoped
    import config
    health = {} if config.PARADIGM_DIRECTION_SIGNALS_ENABLED else {"direction_context": "disabled"}
    remaining = deadline - time.monotonic()
    def online(candidate):
        return query_keys is None or candidate.evidence[0].fingerprint in query_keys

    queries = [c for c in candidates if online(c)]
    stories = getattr(enricher, "paper_stories", None)
    attached = set()
    if stories and queries and remaining > 0:
        try:
            stats["hn_paper_links"] = await stories.collect(candidates, deadline)
        except (sqlite3.DatabaseError, OSError):
            raise
        except Exception as exc:
            stats["hn_paper_links"] = {"failed": type(exc).__name__}
        remaining = deadline - time.monotonic()
    registry = json.loads(REGISTRY.read_text(encoding="utf-8"))
    investigations = {}
    # A cohort is purchased in provider requests per topic, not per paper.
    # Keep the broad background for planned visits; share only specific
    # direction lookups with the remaining verified origins.
    recipients = list(queries)
    if config.PARADIGM_DIRECTION_SIGNALS_ENABLED and remaining > 0:
        investigations = _investigations(candidates, sampled_terms, registry)
        registry = selection_registry(registry, investigations)
        for candidate in candidates:
            if online(candidate):
                continue
            try:
                if topic_origins(candidate, registry, specific_only=True):
                    recipients.append(candidate)
            except (TypeError, ValueError, AttributeError, KeyError):
                continue
        try:
            if recipients:
                options = {"investigations": investigations} if investigations else {}
                await asyncio.wait_for(enricher.direction_signals.attach(recipients, **options), timeout=min(45, remaining))
        except Exception as exc:
            health["direction_context"] = "unknown_" + type(exc).__name__
    benefits = getattr(analyzer, "origin_benefits", {})
    base = registry["bounds"]["community_preflight_seconds"]
    # Extra time for verified backlog, never additional provider credits.
    allowance = max(base, min(len(queries) * 4, max(0, deadline - time.monotonic()) * .15))
    query_deadline = min(deadline, time.monotonic() + allowance)
    semaphore = asyncio.Semaphore(max(getattr(enricher, "concurrency", 4), 1))

    async def one(candidate):
        try:
            async with semaphore:
                enricher._attach_support(candidate, supporting)
                preflight_failed = False
                prepare = getattr(enricher, "preflight_community", None)
                if online(candidate) and callable(prepare) and query_deadline > time.monotonic():
                    try:
                        await prepare(candidate, query_deadline)
                    except asyncio.TimeoutError:
                        from paradigms.search_receipts import record_search
                        record_search(candidate, "community_preflight", "failed", reason="preflight_timeout")
                    except (sqlite3.DatabaseError, OSError):
                        raise
                    except Exception as exc:
                        from paradigms.search_receipts import record_search
                        record_search(candidate, "community_preflight", "failed", reason=type(exc).__name__)
                        preflight_failed = True
                elif online(candidate) and callable(prepare):
                    from paradigms.search_receipts import record_search
                    record_search(candidate, "community_preflight", "not_executed", reason="preflight_time_budget")
                if stories:
                    # Share already checked links with the verified pool,
                    # including papers outside the per-title query budget.
                    stories.attach(candidate)
                for origin in candidate.evidence:
                    if origin.evidence_type not in ORIGIN_EVIDENCE_TYPES or not countable_evidence(candidate, origin):
                        continue
                    receipt = assess(candidate, origin=origin, benefit=benefits.get(origin.fingerprint),
                                     source_health=health if online(candidate) else {
                                         **health, "community_preflight": "not_executed"},
                                     supporting=supporting, investigations=investigations)
                    if preflight_failed and receipt["decision"] != "research":
                        origin.raw.pop("research_focus", None)
                        continue
                    origin.raw["research_focus"] = receipt
                    review_archive.judgment("research_focus", {"origins": [origin]}, receipt)
                outcome = "research" if admitted(candidate) else ("pending" if preflight_failed else "watch")
                if stories and outcome != "pending":
                    attached.update(item.fingerprint for item in candidate.evidence
                                    if item.raw.get("relationship") == "native_paper_share"
                                    and verified_diffusion(candidate, item))
                return outcome
        except (sqlite3.DatabaseError, OSError):
            raise
        except Exception as exc:
            run_audit.event("research_focus_candidate", "failed", candidate.key + ": " + type(exc).__name__)
            return "pending"  # Not watch/reject/completed research.

    outcomes = await gather_scoped(*(one(candidate) for candidate in candidates))
    if stories and "hn_paper_links" in stats:
        stats["hn_paper_links"]["attached"] = len(attached)
    counts = {name: outcomes.count(name) for name in ("research", "watch", "pending")}
    stats["research_focus"] = {"version": VERSION, **counts, "input_count": len(candidates),
        "position": "before_full_extraction_and_main", "technical_rejection_count": 0}
    run_audit.event("research_focus", "selected", f"研究取材 {counts['research']}/{len(candidates)}；"
        f"观察 {counts['watch']}，执行待重试 {counts['pending']}；同工作取证复用，不作技术否定")
    return outcomes


async def select(origins, supporting, *, enricher, analyzer, deadline, stats, query_keys=None,
                 sampled_terms=None):
    """Select before full extraction/document hydration/MAIN, never after prose."""
    from sources.work_evidence_cache import CHECKPOINT
    probes = [probe(item) for item in origins]
    outcomes = await assess_candidates(probes, supporting, enricher=enricher,
        analyzer=analyzer, deadline=deadline, stats=stats, query_keys=query_keys, sampled_terms=sampled_terms)
    for origin, provisional, outcome in zip(origins, probes, outcomes, strict=True):
        for key in ("research_focus", CHECKPOINT):
            if key in provisional.evidence[0].raw:
                origin.raw[key] = copy.deepcopy(provisional.evidence[0].raw[key])
        if outcome == "pending":
            origin.raw.pop("research_focus", None)
    return [origin for origin, outcome in zip(origins, outcomes, strict=True) if outcome == "research"]
