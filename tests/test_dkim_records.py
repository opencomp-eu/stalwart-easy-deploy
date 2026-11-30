"""Tests for scripts/dkim_records.py, with objects as Stalwart 0.16.27 returns them."""

from __future__ import annotations

from scripts.dkim_records import dkim_records, read_from_server

DOMAINS = [{"id": "b", "name": "Example.test"}]


def _signature(key_type: str, selector: str, public_key: str, **extra) -> dict:
    return {
        "@type": key_type,
        "domainId": "b",
        "selector": selector,
        "publicKey": public_key,
        "privateKey": "-----BEGIN PRIVATE KEY-----secret",
        "stage": "active",
        "nextTransitionAt": None,
        **extra,
    }


def test_records_match_stalwart_zone_file_and_list_rsa_first():
    records = dkim_records(
        [
            _signature("Dkim1Ed25519Sha256", "v1-ed25519-20261130", "mRsa2sT+m2UIPI1d56xoqeCLs5VTPzYzCDGMf07rTbQ="),
            _signature("Dkim1RsaSha256", "v1-rsa-20261130", "MIIBIjAN\nBgkq"),
        ],
        DOMAINS,
    )

    assert records == [
        {
            "domain": "example.test",
            "name": "v1-rsa-20261130._domainkey.example.test",
            "type": "TXT",
            "value": "v=DKIM1; k=rsa; h=sha256; p=MIIBIjANBgkq",
            "selector": "v1-rsa-20261130",
            "algorithm": "rsa",
            "stage": "active",
        },
        {
            "domain": "example.test",
            "name": "v1-ed25519-20261130._domainkey.example.test",
            "type": "TXT",
            "value": "v=DKIM1; k=ed25519; h=sha256; p=mRsa2sT+m2UIPI1d56xoqeCLs5VTPzYzCDGMf07rTbQ=",
            "selector": "v1-ed25519-20261130",
            "algorithm": "ed25519",
            "stage": "active",
        },
    ]
    assert all("secret" not in str(record) for record in records)


def test_retired_dkim2_and_incomplete_keys_are_left_out():
    records = dkim_records(
        [
            _signature("Dkim1RsaSha256", "old", "AAA", stage="retired"),
            _signature("Dkim2Ed25519Sha256", "v2", "BBB"),
            _signature("Dkim1RsaSha256", "nokey", ""),
            _signature("Dkim1RsaSha256", "otherdomain", "CCC", domainId="zz"),
            _signature("Dkim1RsaSha256", "next", "DDD", stage="pending"),
        ],
        DOMAINS,
    )

    assert [record["selector"] for record in records] == ["next"]
    assert records[0]["stage"] == "pending"


def test_read_from_server_lists_keys_and_domains():
    asked: list[str] = []

    def list_objects(type_name: str) -> list[dict]:
        asked.append(type_name)
        return DOMAINS if type_name == "Domain" else [_signature("Dkim1RsaSha256", "s", "KEY")]

    assert [record["name"] for record in read_from_server(list_objects)] == ["s._domainkey.example.test"]
    assert asked == ["DkimSignature", "Domain"]
