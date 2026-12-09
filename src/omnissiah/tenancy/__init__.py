"""Vendored org tenancy and org-bound envelope encryption from the shared PLAT-241 interface.

`core` holds the org model, ULID org ids, the role matrix, the `<org_id>#<ENTITY>` key and
`orgs/<org_id>/` prefix builders, and the storage and KMS Protocols. `sealed` holds the
`KeyProvider` protocol, `seal`, `open_`, Envelope v1 and `LocalKeyProvider`. Both are verbatim
copies of the released modules named in `VERSION`; `scripts/sync_tenancy.py` refreshes them,
and Omnissiah's adapters build on their Protocols instead of editing them.
"""
