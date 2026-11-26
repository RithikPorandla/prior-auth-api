"""Clinical code normalization and structural validation interface (D-12)."""

import re
from typing import Protocol

from app.domain.enums import CodeSystem

# CPT: standard 5-digit Category I codes or 4-digit Category II/III/PLA codes ending in F, T, or U.
CPT_CODE_RE: re.Pattern[str] = re.compile(r"^(?:\d{5}|\d{4}[FTU])$")

# HCPCS Level II: single letter A-V followed by 4 digits.
HCPCS_CODE_RE: re.Pattern[str] = re.compile(r"^[A-V]\d{4}$")

# ICD-10-CM: letter + digit + alphanumeric, optional decimal with 1-4 alphanumerics (allows U07.1).
ICD10_CM_CODE_RE: re.Pattern[str] = re.compile(r"^[A-Z]\d[A-Z0-9](?:\.[A-Z0-9]{1,4})?$")


def normalize_code(raw: str) -> str:
    """Strip surrounding whitespace and normalize clinical codes to uppercase."""
    return raw.strip().upper()


class CodeValidator(Protocol):
    """Swappable seam for structural regex validation or a future CMS/AMA catalog lookup."""

    def validate_diagnosis(self, code: str) -> bool: ...

    def validate_procedure(self, code_system: CodeSystem, code: str) -> bool: ...


class RegexCodeValidator:
    """Strict structural regex validator for CPT, HCPCS Level II, and ICD-10-CM codes."""

    def validate_diagnosis(self, code: str) -> bool:
        normalized = normalize_code(code)
        return ICD10_CM_CODE_RE.fullmatch(normalized) is not None

    def validate_procedure(self, code_system: CodeSystem, code: str) -> bool:
        normalized = normalize_code(code)
        if code_system is CodeSystem.CPT:
            return CPT_CODE_RE.fullmatch(normalized) is not None
        if code_system is CodeSystem.HCPCS:
            return HCPCS_CODE_RE.fullmatch(normalized) is not None
        return False
