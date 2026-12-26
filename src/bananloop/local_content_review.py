"""Validation for bounded, explicitly non-authoritative local review evidence."""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any


# The historical source commit identifies the reviewed run. Future checkouts
# carry this exact finding only for matching image, audit and projection bytes.
CARPS_REVIEW_PATH = "docs/reviews/evidence/bl043-aux-cache-local-content-review-20261226.json"
CARPS_REVIEW_SHA256 = "505518507d93e9433c11f986b02283d9f2d2451280a8b8a4e6d6d9417675dfdc"
LEGACY_REVIEW_SHA256 = "35da660044ab6a7218dbf57f1668c62a021e40619026b57d83bb74cb463b0237"
LOCAL_CONTENT_REVIEW_SCHEMA = "bananloop-local-image-content-review-v1"
LOCAL_CONTENT_REVIEW_AUTHORITY = (
    "operator_generated_local_content_review_not_publisher_authenticated"
)
MAX_LOCAL_CONTENT_REVIEW_BYTES = 4096
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_GIT_SHA = re.compile(r"[0-9a-f]{40}\Z")


class LocalContentReviewError(ValueError):
    """A local review packet is malformed, overclaims authority, or is stale."""


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise LocalContentReviewError("local review evidence contains duplicate JSON keys")
        result[key] = value
    return result


def parse_local_content_review(raw: bytes) -> dict[str, Any]:
    """Parse a small local finding without granting it public-attestation authority."""
    if not isinstance(raw, bytes) or len(raw) > MAX_LOCAL_CONTENT_REVIEW_BYTES:
        raise LocalContentReviewError("local review evidence is missing or exceeds 4 KiB")
    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object)
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise LocalContentReviewError("local review evidence must be UTF-8 JSON") from exc
    if not isinstance(value, dict):
        raise LocalContentReviewError("local review evidence must be an object")
    digest = hashlib.sha256(raw).hexdigest()
    fields = {"schema", "authority", "decision", "source", "binding", "finding"}
    if digest == CARPS_REVIEW_SHA256:
        fields.add("local_byte_audit")
    if set(value) != fields:
        raise LocalContentReviewError("local review evidence fields do not match the fixed schema")
    if (value.get("schema") != LOCAL_CONTENT_REVIEW_SCHEMA
            or value.get("authority") != LOCAL_CONTENT_REVIEW_AUTHORITY
            or value.get("decision") != "LOCAL_NON_SEMANTIC_FINDING_FOR_EXACT_BYTES"):
        raise LocalContentReviewError("local review evidence has unsupported authority or decision")

    source = value.get("source")
    if not isinstance(source, dict) or set(source) != {
        "candidate_source_sha", "campaign_id", "campaign_db_sha256", "proposal_digest",
        "proposal_json_sha256", "protocol_review_material_sha256",
    }:
        raise LocalContentReviewError("local review source binding is malformed")
    if (not isinstance(source.get("candidate_source_sha"), str)
            or not _GIT_SHA.fullmatch(source["candidate_source_sha"])
            or not isinstance(source.get("campaign_id"), str)
            or not re.fullmatch(r"c-[0-9a-f]{32}", source["campaign_id"])):
        raise LocalContentReviewError("local review campaign/source identity is malformed")
    for key in ("campaign_db_sha256", "proposal_digest", "proposal_json_sha256",
                "protocol_review_material_sha256"):
        if not isinstance(source.get(key), str) or not _SHA256.fullmatch(source[key]):
            raise LocalContentReviewError("local review source digest is malformed")

    binding = value.get("binding")
    expected_binding = {
        "task_id", "task_version", "pinned_image_id", "audit_sha256",
        "pair_preflight_sha256", "aux_cache_review_material_sha256",
        "pinned_aux_cache_sha256", "clean_aux_cache_sha256",
        "pinned_aux_cache_size", "clean_aux_cache_size",
    }
    if not isinstance(binding, dict) or set(binding) != expected_binding:
        raise LocalContentReviewError("local review image binding is malformed")
    if (binding.get("task_id") != "carps-star-discrepancy-subset-select"
            or binding.get("task_version") != "1.1.0"
            or not isinstance(binding.get("pinned_image_id"), str)
            or not re.fullmatch(r"sha256:[0-9a-f]{64}", binding["pinned_image_id"])):
        raise LocalContentReviewError("local review task/image identity is malformed")
    for key in ("audit_sha256", "pair_preflight_sha256", "aux_cache_review_material_sha256",
                "pinned_aux_cache_sha256", "clean_aux_cache_sha256"):
        if not isinstance(binding.get(key), str) or not _SHA256.fullmatch(binding[key]):
            raise LocalContentReviewError("local review image digest is malformed")
    if (type(binding.get("pinned_aux_cache_size")) is not int
            or type(binding.get("clean_aux_cache_size")) is not int
            or binding["pinned_aux_cache_size"] != 6869
            or binding["clean_aux_cache_size"] != 6869):
        raise LocalContentReviewError("local review aux-cache size is outside the reviewed case")

    finding = value.get("finding")
    expected_counts = {"ctime": 24, "dev": 108, "ino": 24, "struct_padding_hex": 89}
    if (not isinstance(finding, dict)
            or set(finding) != {
                "classification", "record_count", "padding_changed_record_count",
                "changed_record_field_counts", "record_set_equal", "semantic_fields_equal",
                "publisher_authenticated", "image_contents_verified", "formal_verifier_approval",
            }
            or finding.get("classification") != "ONLY_4_BYTE_STRUCT_PADDING_DIFFERS"
            or type(finding.get("record_count")) is not int or finding["record_count"] != 108
            or type(finding.get("padding_changed_record_count")) is not int
            or finding["padding_changed_record_count"] != 89
            or finding.get("changed_record_field_counts") != expected_counts
            or finding.get("record_set_equal") is not True
            or finding.get("semantic_fields_equal") is not True
            or finding.get("publisher_authenticated") is not False
            or finding.get("image_contents_verified") is not False
            or finding.get("formal_verifier_approval") is not False):
        raise LocalContentReviewError("local review finding is malformed or overclaims trust")
    if digest not in (CARPS_REVIEW_SHA256, LEGACY_REVIEW_SHA256):
        raise LocalContentReviewError("local review differs from the independently checked packet")
    return value


def local_content_review_sha256(raw: bytes) -> str:
    """Validate and return the exact-byte digest used by the local evidence channel."""
    parse_local_content_review(raw)
    return hashlib.sha256(raw).hexdigest()


def validate_local_content_review_binding(
        value: dict[str, Any], *, expected_task_id: str,
        expected_image_id: str, expected_audit_sha256: str,
        expected_aux_cache_review_sha256: str) -> None:
    """Bind a local finding to the independently reconstructed Core image evidence."""
    binding = value["binding"]
    if (binding["task_id"] != expected_task_id
            or binding["pinned_image_id"] != expected_image_id
            or binding["audit_sha256"] != expected_audit_sha256
            or binding["aux_cache_review_material_sha256"] != expected_aux_cache_review_sha256):
        raise LocalContentReviewError("local review evidence does not bind to Core image evidence")
