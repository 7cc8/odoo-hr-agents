"""Scoped, metadata-only discovery for trusted Odoo capability specifications."""
from __future__ import annotations

import json
from collections import OrderedDict
from dataclasses import dataclass, replace
from hashlib import sha256
from hmac import digest
from secrets import token_bytes
from threading import Lock
from time import monotonic
from typing import Any, Literal
from xml.parsers.expat import ExpatError
from xmlrpc.client import Fault, ProtocolError, ResponseError

from execution_control import check_execution
from odoo_config_manager import OdooExecutionScope, current_odoo_scope
from odoo_readonly_repository import (
    OdooReadonlyAuthenticationError,
    OdooReadonlyRepository,
)

CapabilityStatus = Literal[
    "available", "missing_model", "missing_module", "permission_denied",
    "authentication_failed", "introspection_restricted", "access_probe_unsupported",
    "schema_incompatible", "service_unavailable", "unknown",
]
Operation = Literal["read", "create", "write", "unlink"]
_RPC_FAILURES = (Fault, ProtocolError, ResponseError, ExpatError, OSError, OdooReadonlyAuthenticationError)


@dataclass(frozen=True)
class RequiredField:
    name: str
    type: str
    relation: str | None = None
    stored: bool | None = None
    writable: bool = False


@dataclass(frozen=True)
class CapabilityRequirement:
    """One confirmed model contract. Alternate models need their own contract."""
    model: str
    fields: tuple[RequiredField, ...]
    operation: Operation = "read"
    module: str | None = None
    relational_default_fields: tuple[RequiredField, ...] = ()

    def __post_init__(self):
        if self.operation not in ("read", "create", "write", "unlink"):
            raise ValueError("Invalid Odoo permission operation")
        ordered = tuple(sorted(self.fields, key=lambda field: field.name))
        if len({field.name for field in ordered}) != len(ordered):
            raise ValueError("Duplicate Odoo field requirement")
        object.__setattr__(self, "fields", ordered)


@dataclass(frozen=True)
class CapabilityProfile:
    """Model and schema evidence. Record access, business rules and approval are separate."""
    requirement: CapabilityRequirement
    status: CapabilityStatus = "unknown"
    model_exists: bool | None = None
    module_installed: bool | None = None
    visible_fields: tuple[str, ...] = ()
    schema_compatible: bool | None = None
    schema_fingerprint: str | None = None
    model_permission: bool | None = None
    access_probe: str | None = None
    effective_company_id: int | None = None
    relational_defaults: tuple[tuple[str, int], ...] = ()


def _failure(exc: Exception) -> CapabilityStatus:
    if isinstance(exc, OdooReadonlyAuthenticationError):
        return "authentication_failed"
    if isinstance(exc, (Fault, ProtocolError)):
        code = exc.faultCode if isinstance(exc, Fault) else exc.errcode
        if (isinstance(exc, Fault) and code == 3) or code == 401:
            return "authentication_failed"
        if (isinstance(exc, Fault) and code == 4) or code == 403:
            return "permission_denied"
        if isinstance(exc, ProtocolError) and (code == 429 or code >= 500):
            return "service_unavailable"
    if isinstance(exc, PermissionError):
        return "permission_denied"
    if isinstance(exc, OSError):
        return "service_unavailable"
    return "unknown"


def classify_read_failure(exc: Exception, model: str) -> CapabilityStatus:
    """Classify a data read failure using the same evidence as discovery."""
    return "missing_model" if _missing_model(exc, model) else _failure(exc)


def _missing_model(exc: Exception, model: str) -> bool:
    return (
        isinstance(exc, Fault) and exc.faultCode in (1, 2)
        and any(line.strip() in (f"Object {model} doesn't exist", f"odoo.exceptions.UserError: Object {model} doesn't exist")
                for line in exc.faultString.splitlines())
    )


def _missing_method(exc: Exception, model: str, method: str) -> bool:
    if not isinstance(exc, Fault) or exc.faultCode != 1:
        return False
    messages = (
        f"AttributeError: The method '{model}.{method}' does not exist",
        f"AttributeError: The method '{method}' does not exist on the model '{model}'",
    )
    lines = exc.faultString.strip().splitlines()
    return bool(lines and lines[-1].strip() in messages)



def _positive_id(value) -> bool:
    return type(value) is int and value > 0


@dataclass
class _AccountEvidence:
    credential: bytes
    observation: tuple[int, int | None, tuple[int, ...]] | None = None


class CapabilityResolver:
    """Use the existing repository transport. Cache metadata after a fresh company check."""

    def __init__(self, *, max_entries: int = 128):
        if max_entries < 1:
            raise ValueError("Capability cache capacity must be positive")
        self._max_entries = max_entries
        self._lock = Lock()
        self._key = token_bytes(32)
        self._accounts: OrderedDict[str, _AccountEvidence] = OrderedDict()
        self._cache: OrderedDict[tuple, tuple[float, CapabilityProfile]] = OrderedDict()

    def invalidate(self) -> None:
        """Clear evidence and prevent concurrent discoveries from publishing stale entries."""
        with self._lock:
            self._accounts.clear()
            self._cache.clear()

    def _discard_account(self, account: str) -> None:
        """Forget one account and its cache entries while holding the resolver lock."""
        self._accounts.pop(account, None)
        for key in tuple(self._cache):
            if key[0] == account:
                del self._cache[key]

    def _company_evidence(self, repository: OdooReadonlyRepository) -> tuple[int, int | None, tuple[int, ...]] | CapabilityStatus:
        # Reuse the repository's serialized transport, with no cached company list.
        try:
            with repository._rpc_lock:
                repository._ensure_connected()
                uid = repository.uid
            if not _positive_id(uid):
                return "authentication_failed"
            users = repository._execute_kw(
                "res.users", "read", [[uid]], {"fields": ["company_id", "company_ids"]},
            )
        except _RPC_FAILURES as exc:
            return _failure(exc)
        if not isinstance(users, list) or len(users) != 1 or not isinstance(users[0], dict):
            return "unknown"
        company_ids = users[0].get("company_ids")
        primary = users[0].get("company_id")
        if not isinstance(company_ids, list) or not company_ids or not all(map(_positive_id, company_ids)):
            return "unknown"
        primary_id = None
        if isinstance(primary, (list, tuple)) and len(primary) == 2 and _positive_id(primary[0]):
            primary_id = primary[0]
        return uid, primary_id, tuple(sorted(set(company_ids)))

    def discover(
        self, requirement: CapabilityRequirement, *, scope: OdooExecutionScope,
        repository: OdooReadonlyRepository, use_cache: bool = True,
    ) -> CapabilityProfile:
        check_execution()
        profile = CapabilityProfile(requirement)
        active = current_odoo_scope()
        if (
            not scope.matches_repository(repository)
            or (active is not None and active != scope)
            or getattr(repository, "company_id", scope.company_id) != scope.company_id
        ):
            return replace(profile, status="permission_denied")

        account = scope.identity
        credential = digest(self._key, scope.config["api_key"].encode(), "sha256")
        with self._lock:
            state = self._accounts.get(account)
            if state is None or state.credential != credential:
                self._discard_account(account)
                state = self._accounts[account] = _AccountEvidence(credential)
                if len(self._accounts) > self._max_entries:
                    self._discard_account(next(iter(self._accounts)))
            self._accounts.move_to_end(account)

        observation = self._company_evidence(repository)
        with self._lock:
            # Object identity is the generation. An older request cannot restore it.
            if self._accounts.get(account) is not state:
                return profile
            if isinstance(observation, str):
                self._discard_account(account)
                return replace(profile, status=observation)
            if state.observation is not None and state.observation != observation:
                self._discard_account(account)
                state = self._accounts[account] = _AccountEvidence(credential)
            state.observation = observation
            _, primary, companies = observation
            company = primary if scope.company_id is None else scope.company_id
            if company is None:
                return profile
            if not _positive_id(company) or company not in companies:
                return replace(profile, status="permission_denied")
            key = (account, scope.company_id, company, requirement)
            cached = self._cache.get(key) if use_cache else None
            if cached and cached[0] > monotonic():
                self._cache.move_to_end(key)
                return cached[1]
            if cached:
                del self._cache[key]

        result = self._probe(profile, repository, {"allowed_company_ids": [company]})
        if requirement.operation != "read":
            result = replace(result, effective_company_id=company)
        check_execution()
        if not scope.matches_repository(repository):
            return replace(profile, status="permission_denied")
        with self._lock:
            if self._accounts.get(account) is not state:
                return profile
            if result.status == "authentication_failed":
                self._discard_account(account)
            ttl = {"available": 300, "missing_model": 60, "missing_module": 60, "schema_incompatible": 60}.get(result.status)
            if use_cache and ttl is not None:
                self._cache[key] = (monotonic() + ttl, result)
                self._cache.move_to_end(key)
                if len(self._cache) > self._max_entries:
                    self._cache.popitem(last=False)
        return result

    def _probe(
        self, profile: CapabilityProfile, repository: OdooReadonlyRepository, context: dict[str, Any],
    ) -> CapabilityProfile:
        requirement = profile.requirement
        required = requirement.fields
        model = requirement.model
        writing = requirement.operation != "read"
        attributes = ["type", "relation", "required", "store"]
        if writing:
            attributes += ["readonly", "size"]
        fields_arg = [] if requirement.operation == "create" else [[field.name for field in required] or ["id"]]
        try:
            metadata = repository._execute_kw(model, "fields_get", fields_arg, {
                "context": context, "attributes": attributes,
            })
        except _RPC_FAILURES as exc:
            status = _failure(exc)
            if status == "unknown" and _missing_model(exc, model):
                return self._missing(profile, repository, context)
            return replace(profile, status="introspection_restricted" if status == "permission_denied" else status)

        if not isinstance(metadata, dict) or any(not isinstance(value, dict) for value in metadata.values()):
            return profile
        profile = replace(profile, model_exists=True)
        visible = tuple(field.name for field in required if field.name in metadata)
        profile = replace(profile, visible_fields=visible)
        if not metadata or len(visible) != len(required):
            return replace(profile, status="introspection_restricted")
        schema = tuple(
            (field.name, *(metadata[field.name].get(attr) for attr in ("type", "relation", "required", "store")))
            for field in required
        )
        if any(
            not isinstance(kind, str) or (relation not in (None, False) and not isinstance(relation, str))
            or any(flag is not None and type(flag) is not bool for flag in (mandatory, stored))
            for _, kind, relation, mandatory, stored in schema
        ):
            return profile
        compatible = all(
            expected.type == row[1]
            and (expected.relation is None or expected.relation == row[2])
            and (expected.stored is None or expected.stored == row[4])
            for expected, row in zip(required, schema)
        )
        fingerprint = sha256(json.dumps((model, requirement.operation, requirement.module,
            [(field.name, field.type, field.relation) for field in required], schema),
            separators=(",", ":")).encode()).hexdigest()
        if writing and compatible:
            write_schema = {}
            for field in required:
                field_meta = metadata[field.name]
                if field.writable and field_meta.get("readonly") is not False:
                    return replace(profile, status="schema_incompatible")
                size = field_meta.get("size")
                if size is not None and size is not False and (not _positive_id(size)):
                    return profile
                write_schema[field.name] = size
            defaults = {}
            create_requirements = ()
            if requirement.operation == "create":
                if any(type(info.get("required")) is not bool or type(info.get("readonly")) is not bool
                       or not isinstance(info.get("type"), str) for info in metadata.values()):
                    return profile
                create_requirements = tuple(sorted(
                    (name, field["type"], field.get("relation"))
                    for name, field in metadata.items()
                    if field["required"] and not field["readonly"]
                ))
                supplied = {field.name for field in required if field.writable}
                missing = {name for name, *_ in create_requirements} - supplied
                if "company_id" in metadata and "company_id" not in supplied:
                    missing.add("company_id")
                if missing:
                    try:
                        defaults = repository._execute_kw(model, "default_get", [sorted(missing)], {"context": context})
                    except _RPC_FAILURES as exc:
                        return replace(profile, status=_failure(exc))
                    if not isinstance(defaults, dict) or any(
                        name not in defaults or defaults[name] is None
                        or (defaults[name] is False and metadata[name]["type"] != "boolean")
                        or (isinstance(defaults[name], str) and not defaults[name].strip())
                        for name in missing
                    ):
                        return replace(profile, status="schema_incompatible")
                    defaults = {name: defaults[name] for name in sorted(missing)}
                    allowed_relations = {field.name: field for field in requirement.relational_default_fields}
                    proven_relations = []
                    for name, value in defaults.items():
                        info = metadata[name]
                        if (name not in allowed_relations and not info.get("relation")
                                and info["type"] not in {"many2one", "one2many", "many2many", "reference", "many2one_reference"}):
                            continue
                        expected = allowed_relations.get(name)
                        if (expected is None or info["type"] != expected.type
                                or info.get("relation") != expected.relation
                                or info.get("store") is not True or not _positive_id(value)):
                            return replace(profile, status="schema_incompatible")
                        proven_relations.append((name, value))
                    profile = replace(profile, relational_defaults=tuple(proven_relations))
                    if "company_id" in defaults and (not _positive_id(defaults["company_id"])
                                                     or defaults["company_id"] != context["allowed_company_ids"][0]):
                        return replace(profile, status="permission_denied")
            try:
                canonical = json.dumps((fingerprint, write_schema, create_requirements, defaults),
                                       sort_keys=True, separators=(",", ":"), allow_nan=False)
            except (ValueError, TypeError):
                return profile
            fingerprint = sha256(canonical.encode()).hexdigest()
        profile = replace(profile, schema_compatible=compatible, schema_fingerprint=fingerprint)
        if not compatible:
            return replace(profile, status="schema_incompatible")

        for method, args, options in (
            ("check_access_rights", [requirement.operation], {"raise_exception": False}),
            ("has_access", [[], requirement.operation], {}),
        ):
            try:
                allowed = repository._execute_kw(model, method, args, {"context": context, **options})
            except _RPC_FAILURES as exc:
                status = _failure(exc)
                if status == "unknown" and _missing_method(exc, model, method):
                    continue
                return replace(profile, status=status, access_probe=method,
                               model_permission=False if status == "permission_denied" else None)
            if type(allowed) is not bool:
                return replace(profile, access_probe=method)
            return replace(profile, status="available" if allowed else "permission_denied",
                           access_probe=method, model_permission=allowed)
        return replace(profile, status="access_probe_unsupported")

    def _missing(
        self, profile: CapabilityProfile, repository: OdooReadonlyRepository, context: dict[str, Any],
    ) -> CapabilityProfile:
        profile = replace(profile, model_exists=False, status="missing_model")
        module = profile.requirement.module
        if module is None:
            return profile
        try:
            rows = repository._execute_kw("ir.module.module", "search_read", [[["name", "=", module]]], {
                "fields": ["name", "state"], "limit": 1, "context": context,
            })
        except _RPC_FAILURES as exc:
            status = _failure(exc)
            if status in ("authentication_failed", "service_unavailable"):
                return replace(profile, status=status)
            return profile
        if isinstance(rows, list) and len(rows) == 1 and isinstance(rows[0], dict) and rows[0].get("name") == module:
            if rows[0].get("state") == "installed":
                return replace(profile, module_installed=True)
            if rows[0].get("state") == "uninstalled":
                return replace(profile, status="missing_module", module_installed=False)
        return profile
