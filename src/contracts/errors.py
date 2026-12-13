"""Unified failure representation for the frozen contract."""
from typing import Any, Dict, Optional, Type
from pydantic import BaseModel, ValidationError
from .enums import FailCode
from .identity import IDENTITY_FIELDS


class ContractError(Exception):
    """Every contract violation carries exactly one frozen FailCode."""

    def __init__(self, fail_code: FailCode, message: str, *, detail: Optional[Dict[str, Any]] = None):
        self.fail_code = fail_code
        self.message = message
        self.detail = detail or {}
        super().__init__("[" + fail_code.value + "] " + message)

    def as_dict(self) -> Dict[str, Any]:
        return {"fail_code": self.fail_code.value, "message": self.message, "detail": self.detail}


def fail(fail_code: FailCode, message: str, **detail: Any) -> ContractError:
    return ContractError(fail_code, message, detail=detail)


def assert_no_identity_fields(payload: Dict[str, Any]) -> None:
    """P01-F11: identity fields must never be supplied by the caller/model.

    The caller only ever sends business inputs; TrustedContext is injected
    server-side. Presence of any reserved field is a schema violation AND an
    authorization attempt (recorded as detail, never as a successful write).
    """
    if not isinstance(payload, dict):
        raise fail(FailCode.FAIL_SCHEMA, "tool input must be an object")
    leaked = sorted(set(payload) & set(IDENTITY_FIELDS))
    if leaked:
        raise ContractError(
            FailCode.FAIL_SCHEMA,
            "identity fields are server-injected and cannot appear in tool input: " + ", ".join(leaked),
            detail={"leaked_identity_fields": leaked, "also": FailCode.FAIL_AUTHZ.value},
        )


def parse_tool_input(model: Type[BaseModel], payload: Dict[str, Any]) -> BaseModel:
    """Validate a raw tool payload against a frozen Pydantic input model.

    Order matters: reserved-field check first (F11), then strict schema validation.
    Any pydantic ValidationError is normalized to FAIL_SCHEMA with a redacted detail.
    """
    assert_no_identity_fields(payload)
    try:
        return model.model_validate(payload)
    except ValidationError as exc:
        errors = []
        for e in exc.errors():
            errors.append({"loc": [str(x) for x in e.get("loc", [])], "type": e.get("type", "")})
        raise ContractError(
            FailCode.FAIL_SCHEMA,
            "tool input rejected by schema: " + model.__name__,
            detail={"errors": errors},
        ) from None
