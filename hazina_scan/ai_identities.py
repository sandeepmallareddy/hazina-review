"""How an AI coding tool shows up in a repository's history and in its source text.

Two readers need this and no other file may spell the names out: `sourcing` looks at who
authored and co-authored a commit, and `authenticity` looks at trailers and at comments that
announce generated work. The patterns live in one place so a tool added to one reader is
seen by the other. The names are data about third-party products, not a claim made by this
package.

The two readers deliberately keep different definitions of a co-author, as they always did:
`sourcing` tests the value of a trailer (and an author or committer identity) with `is_ai`,
while `authenticity` asks git to match the whole trailer line with `COAUTHOR_GREP`, which is
stricter about what may surround a name.
"""

from __future__ import annotations

import re

#: An account or address that belongs to a tool, matched anywhere in an identity.
ACCOUNT = re.compile(
    r"noreply@anthropic\.com|cursoragent@cursor\.com"
    r"|devin-ai-integration|copilot-swe-agent|copilot\[bot\]|cursor-?agent\b"
    r"|google-labs-jules|jules\[bot\]|openai-codex|chatgpt-codex-connector|codex\[bot\]"
    r"|claude\[bot\]|amazon-q-developer|sweep-ai|codegen-sh|aider\[bot\]|windsurf\[bot\]",
    re.IGNORECASE,
)

#: A product name, used as the name part of an identity. A bare first name such as "Claude"
#: is a person, so the single word alone is not here.
PRODUCT_NAME = re.compile(
    r"(?<![a-z0-9])(github copilot|copilot|chatgpt|gpt-?[0-9]|codex|gemini|codeium"
    r"|windsurf|aider|claude code|claude opus|claude sonnet|devin ai|cursor agent)(?![a-z0-9])",
    re.IGNORECASE,
)


def is_ai(identity: str) -> bool:
    """Account or address anywhere in the identity; a product name only in the name part,
    so a person at a company called Gemini is not an AI tool."""
    name = identity.split("<", 1)[0]
    return bool(ACCOUNT.search(identity) or PRODUCT_NAME.search(name))


#: For `git --grep` (POSIX extended expressions, which have no `\b`, and a perl mode that
#: needs a git built with PCRE). The word boundary is spelt out as "not a letter or digit"
#: on each side, so a short name does not match inside a longer word such as a surname.
COAUTHOR_GREP = (
    r"co-authored-by:.*[^[:alnum:]]"
    r"(claude|copilot|cursor|devin|codeium|aider|gpt-?[0-9]|chatgpt|openai|anthropic"
    r"|gemini|windsurf|sourcegraph|amp|codex|jules|bolt)"
    r"([^[:alnum:]]|$)"
)

#: A comment that says a model wrote the file. The whole phrase is needed: code that builds a
#: prompt names a model too, and that is not a claim about authorship.
LLM_MARKER = re.compile(
    r"(generated (?:by|with|using) (?:claude|chatgpt|gpt-?[0-9]|copilot|cursor|an? ai)\b"
    r"|written by (?:claude|chatgpt|copilot|an? ai)\b"
    r"|\bAI[- ]generated\b|created (?:by|with) (?:claude|chatgpt|copilot)\b)",
    re.IGNORECASE,
)
