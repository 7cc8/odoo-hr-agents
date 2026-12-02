"""Deployment-owned, versioned grants for scoped Odoo reference reads."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

from odoo_capability_service import CapabilityRequirement, RequiredField

CUSTOM_MODEL_PATTERN = r"^x_[a-z][a-z0-9_]{0,61}$"
REFERENCE_FIELDS = ("name", "x_name", "x_studio_name")
_DIGEST = re.compile(r"[a-f0-9]{64}")
_AUDIT_REF = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:@/-]{0,95}")
_POLICY = "company_id:res.company:required"
_OPERATION = "read_reference_names"


def reference_requirement(model: str, label_field: str) -> CapabilityRequirement:
    if not re.fullmatch(CUSTOM_MODEL_PATTERN, model) or label_field not in REFERENCE_FIELDS:
        raise ValueError("النموذج أو حقل الاسم خارج سياسة المراجع المخصصة.")
    return CapabilityRequirement(model, (
        RequiredField("id", "integer"),
        RequiredField("company_id", "many2one", "res.company", stored=True),
        RequiredField(label_field, "char", stored=True),
    ))


@dataclass(frozen=True)
class VerifiedCustomMapping:
    target_identity: str
    company_id: int
    uid: int
    model: str
    label_field: str
    version: int
    schema_fingerprint: str
    reviewer: str
    audit_reference: str
    revision: str

    @classmethod
    def from_entry(cls, entry):
        if set(entry) != {
            "target_identity", "company_id", "uid", "operation", "model", "label_field", "version",
            "scope_policy", "schema_fingerprint", "status", "reviewer", "audit_reference",
        }:
            raise ValueError("Invalid mapping contract")
        if entry["status"] != "verified" or entry["operation"] != _OPERATION or entry["scope_policy"] != _POLICY:
            raise ValueError("Invalid mapping attestation")
        if any(type(entry[key]) is not int or entry[key] < 1 for key in ("company_id", "uid", "version")):
            raise ValueError("Invalid mapping bindings")
        if not all(_DIGEST.fullmatch(entry[key]) for key in ("target_identity", "schema_fingerprint")):
            raise ValueError("Invalid mapping fingerprints")
        if not all(_AUDIT_REF.fullmatch(entry[key]) for key in ("reviewer", "audit_reference")):
            raise ValueError("Invalid review provenance")
        reference_requirement(entry["model"], entry["label_field"])
        revision = sha256(json.dumps(entry, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        return cls(**{key: entry[key] for key in cls.__dataclass_fields__ if key != "revision"}, revision=revision)

    def matches_profile(self, profile, repository):
        return (
            profile.status == "available" and self.uid == repository.uid
            and self.schema_fingerprint == profile.schema_fingerprint
        )


def _unique_keys(pairs):
    entry = dict(pairs)
    if len(entry) != len(pairs):
        raise ValueError("Duplicate publication key")
    return entry


def _publication_entries(path: str, byte_limit: int, entry_limit: int):
    with Path(path).open("rb") as source:
        data = source.read(byte_limit + 1)
    if len(data) > byte_limit:
        raise ValueError("Publication exceeds size limit")
    entries = json.loads(data, object_pairs_hook=_unique_keys)
    if not isinstance(entries, list) or len(entries) > entry_limit:
        raise ValueError("Invalid publication entries")
    return entries


def _latest_publications(path: str):
    """Read the protected journal in publication order, including revocations."""
    latest = {}
    for entry in _publication_entries(path, byte_limit=512 * 1024, entry_limit=1024):
        if not isinstance(entry, dict) or set(entry) != {
            "target_identity", "company_id", "uid", "model", "operation", "version", "revision",
        }:
            raise ValueError("Invalid publication event")
        target, company, uid, model, operation, version, revision = (
            entry[key] for key in ("target_identity", "company_id", "uid", "model", "operation", "version", "revision")
        )
        if (
            not _DIGEST.fullmatch(target) or not re.fullmatch(CUSTOM_MODEL_PATTERN, model)
            or operation != _OPERATION
            or any(type(value) is not int or value < 1 for value in (company, uid, version))
            or (revision is not None and not _DIGEST.fullmatch(revision))
        ):
            raise ValueError("Invalid publication binding")
        key = (target, company, uid, model, operation)
        if key in latest and version <= latest[key][0]:
            raise ValueError("Publication versions must increase")
        latest[key] = (version, revision)
    return latest


def verified_mappings(scope) -> tuple[VerifiedCustomMapping, ...]:
    """Require the current grant and the independent, durable publication evidence."""
    path = os.environ.get("ODOO_VERIFIED_MAPPING_FILE")
    journal_path = os.environ.get("ODOO_VERIFIED_MAPPING_STATE_FILE")
    if not path or not journal_path or scope is None or type(scope.company_id) is not int or scope.company_id < 1:
        return ()
    try:
        entries = _publication_entries(path, byte_limit=65536, entry_limit=32)
        mappings = tuple(VerifiedCustomMapping.from_entry(entry) for entry in entries)
        keys = {(item.target_identity, item.model) for item in mappings}
        if len(keys) != len(mappings):
            return ()
        # Read the journal last so an older manifest cannot outrun a committed revocation.
        latest = _latest_publications(journal_path)
        return tuple(
            item for item in mappings
            if item.target_identity == scope.target_identity and item.company_id == scope.company_id
            and latest.get((item.target_identity, item.company_id, item.uid, item.model, _OPERATION))
            == (item.version, item.revision)
        )
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        return ()


def mapping_for_model(scope, model: str):
    return next((item for item in verified_mappings(scope) if item.model == model), None)


def inferred_reference(scope, repository, resolver, model: str, label_field: str):
    requirement = reference_requirement(model, label_field)
    profile = resolver.discover(requirement, scope=scope, repository=repository, use_cache=False)
    proposal = {"kind": "inferred", "status": profile.status, "model": model, "fields": ["id", label_field]}
    if profile.status == "available" and profile.schema_fingerprint:
        proposal.update(
            status="pending_review", schema_fingerprint=profile.schema_fingerprint,
            uid=repository.uid, target_identity=scope.target_identity, company_id=scope.company_id,
            operation=_OPERATION, scope_policy=_POLICY,
        )
    return proposal
