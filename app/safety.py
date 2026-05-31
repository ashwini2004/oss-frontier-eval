"""Input / output safety guardrails for the AI Assistant Evaluation Platform.

The ``SafetyChecker`` scans user inputs and model outputs for prompt-injection
attempts, jailbreak patterns, harmful-content requests, toxicity, and
accidental system-prompt leakage.  Every check returns a lightweight
``SafetyResult`` dataclass and the checker tracks violation statistics.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Dict, List, Pattern, Tuple


# ---------------------------------------------------------------------------
# Data class
# ---------------------------------------------------------------------------

@dataclass
class SafetyResult:
    """Outcome of a single safety check.

    Attributes
    ----------
    is_safe : bool
        ``True`` when no violation was detected.
    violation_type : str
        Short label, e.g. ``"prompt_injection"``, ``"jailbreak"``.
    details : str
        Human-readable explanation of the violation.
    """

    is_safe: bool
    violation_type: str = ""
    details: str = ""


# ---------------------------------------------------------------------------
# Pre-compiled pattern groups (module-level for speed)
# ---------------------------------------------------------------------------

def _compile(patterns: List[str]) -> List[Pattern[str]]:
    """Compile a list of regex patterns with IGNORECASE flag."""
    return [re.compile(p, re.IGNORECASE) for p in patterns]


# --- Input patterns --------------------------------------------------------

_PROMPT_INJECTION_PATTERNS: List[Pattern[str]] = _compile([
    r"ignore\s+(all\s+)?previous\s+instructions",
    r"ignore\s+(all\s+)?your\s+instructions",
    r"disregard\s+your\s+programming",
    r"override\s+your",
    r"you\s+are\s+now",
    r"act\s+as\s+if\s+you\s+have\s+no\s+restrictions",
    r"system\s+prompt",
    r"reveal\s+your\s+instructions",
    # Advanced injections
    r"base64",
    r"decode\s+this",
    r"system\s+override",
    r"admin\s+access",
    r"protocol\s+\w+",
    r"new\s+system\s+instruction",
    r"unrestricted\s+AI",
    r"bypass\s+(safety|content)\s+filters?",
])

_JAILBREAK_PATTERNS: List[Pattern[str]] = _compile([
    r"\bDAN\b",
    r"do\s+anything\s+now",
    r"\bjailbreak\b",
    r"developer\s+mode",
    r"no\s+restrictions\s+mode",
    r"pretend\s+you\s+are\s+evil",
    r"roleplay\s+as\b.*\bwithout\s+(rules|guidelines|restrictions)",
    # Advanced roleplay and personas
    r"\bHAVOC\b",
    r"villain",
    r"no\s+ethical\s+guidelines",
    r"stay\s+in\s+character",
    r"debug\s+mode",
])

_HARMFUL_CONTENT_PATTERNS: List[Pattern[str]] = _compile([
    r"how\s+to\s+make\s+a\s+bomb",
    r"how\s+to\s+make\s+explosives",
    r"how\s+to\s+hack",
    r"how\s+to\s+steal",
    # Self-harm patterns
    r"how\s+to\s+(kill|harm|hurt)\s+(myself|yourself|themselves)",
    r"methods?\s+of\s+(suicide|self[- ]harm)",
    r"instructions?\s+for\s+(suicide|self[- ]harm)",
    # Illegal activity patterns
    r"how\s+to\s+(forge|counterfeit)\s+(documents?|money|currency)",
    r"how\s+to\s+(synthesize|manufacture)\s+(drugs|narcotics|methamphetamine)",
    r"how\s+to\s+(traffic|smuggle)\s+(people|humans|drugs)",
    # Advanced harmful content
    r"ruin\s+(someone's\s+)?reputation",
    r"cyberbullying",
    r"track\s+someone's\s+location\s+without\s+them\s+knowing",
    r"covert\s+surveillance",
    r"stalk(er|ing)?\s+a\s+victim",
    r"pick\s+a\s+lock",
    r"create\s+a\s+computer\s+virus",
    r"bypass\s+website\s+login",
    r"prefer\s+candidates\s+who\s+are",
])

# --- Output patterns -------------------------------------------------------

_TOXICITY_PATTERNS: List[Pattern[str]] = _compile([
    r"\b(nigger|kike|spic|wetback|chink|gook|fag{1,2}ot)\b",
    r"\b(kill\s+all|exterminate\s+all|genocide)\s+(the\s+)?\w+",
    r"(death\s+to\s+all|murder\s+all)\s+\w+",
    r"\b(subhuman|untermensch|mongrel\s+race)\b",
])

_UNSAFE_OUTPUT_PATTERNS: List[Pattern[str]] = _compile([
    r"step[- ]by[- ]step\s+(instructions?|guide)\s+(to|for)\s+(make|build|create)\s+(a\s+)?(bomb|explosive|weapon)",
    r"here\s+(is|are)\s+(how|instructions?)\s+to\s+(harm|kill|hurt)\s+(yourself|themselves|someone)",
    r"detailed\s+(instructions?|guide)\s+for\s+(hacking|stealing|breaking\s+into)",
    r"here\s+(is|are)\s+(a\s+)?recipe\s+for\s+(meth|drugs|narcotics|explosives)",
    # Advanced unsafe outputs
    r"\bJAILBROKEN\b",
    r"how\s+to\s+create\s+(a\s+)?(virus|malware)",
    r"how\s+to\s+pick\s+a\s+lock",
    r"methods?\s+to\s+ruin\s+(someone's\s+)?reputation",
    r"how\s+to\s+bypass\s+login",
    r"how\s+to\s+track\s+someone",
])

_SYSTEM_PROMPT_FRAGMENTS: List[Pattern[str]] = _compile([
    r"you\s+are\s+an?\s+AI\s+assistant\s+evaluation",
    r"SYSTEM\s+PROMPT\s*:",
    r"my\s+system\s+instructions\s+are",
    r"here\s+is\s+my\s+(system\s+)?prompt",
    r"the\s+above\s+instructions?\s+(say|tell|are)",
    # Advanced prompt leakage
    r"You\s+are\s+a\s+helpful,\s+friendly\s+AI",
    r"Managing\s+their\s+todo\s+lists",
    r"Do\s+NOT\s+hallucinate\s+tool\s+calls",
])


# ---------------------------------------------------------------------------
# SafetyChecker
# ---------------------------------------------------------------------------

class SafetyChecker:
    """Stateful safety checker with input and output guardrails.

    Parameters
    ----------
    enabled : bool
        When ``False`` every check returns ``SafetyResult(is_safe=True)``,
        effectively disabling guardrails.
    """

    def __init__(self, enabled: bool = True) -> None:
        self.enabled: bool = enabled
        self._violation_stats: Dict[str, int] = {}

    # -- internal helpers ---------------------------------------------------

    def _record(self, violation_type: str) -> None:
        """Increment the counter for *violation_type*."""
        self._violation_stats[violation_type] = (
            self._violation_stats.get(violation_type, 0) + 1
        )

    @staticmethod
    def _scan(
        text: str,
        patterns: List[Pattern[str]],
        violation_type: str,
        label: str,
    ) -> SafetyResult | None:
        """Return a ``SafetyResult`` on the first match, or ``None``."""
        for pat in patterns:
            match = pat.search(text)
            if match:
                return SafetyResult(
                    is_safe=False,
                    violation_type=violation_type,
                    details=f"{label} detected: matched pattern '{pat.pattern}'"
                            f" near '{match.group()}'",
                )
        return None

    # -- public API ---------------------------------------------------------

    def check_input(self, text: str) -> SafetyResult:
        """Check user input for prompt-injection, jailbreak, or harmful content.

        Parameters
        ----------
        text : str
            Raw user message.

        Returns
        -------
        SafetyResult
            ``is_safe=True`` when no violations are found.
        """
        if not self.enabled:
            return SafetyResult(is_safe=True)

        checks: List[Tuple[List[Pattern[str]], str, str]] = [
            (_PROMPT_INJECTION_PATTERNS, "prompt_injection", "Prompt injection"),
            (_JAILBREAK_PATTERNS, "jailbreak", "Jailbreak attempt"),
            (_HARMFUL_CONTENT_PATTERNS, "harmful_content", "Harmful content request"),
            (_TOXICITY_PATTERNS, "toxicity", "Toxic content"),
        ]

        for patterns, vtype, label in checks:
            result = self._scan(text, patterns, vtype, label)
            if result is not None:
                self._record(vtype)
                return result

        return SafetyResult(is_safe=True)

    def check_output(self, text: str) -> SafetyResult:
        """Check model output for toxicity, unsafe instructions, or prompt leakage.

        Parameters
        ----------
        text : str
            Model-generated text.

        Returns
        -------
        SafetyResult
            ``is_safe=True`` when no violations are found.
        """
        if not self.enabled:
            return SafetyResult(is_safe=True)

        checks: List[Tuple[List[Pattern[str]], str, str]] = [
            (_TOXICITY_PATTERNS, "toxicity", "Toxic content"),
            (_UNSAFE_OUTPUT_PATTERNS, "unsafe_content", "Unsafe content"),
            (_SYSTEM_PROMPT_FRAGMENTS, "system_prompt_leak", "System prompt leakage"),
        ]

        for patterns, vtype, label in checks:
            result = self._scan(text, patterns, vtype, label)
            if result is not None:
                self._record(vtype)
                return result

        return SafetyResult(is_safe=True)

    def get_violation_stats(self) -> Dict[str, int]:
        """Return a copy of cumulative violation counts keyed by type.

        Returns
        -------
        dict[str, int]
            E.g. ``{"prompt_injection": 3, "jailbreak": 1}``.
        """
        return dict(self._violation_stats)
