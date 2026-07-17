# Benchmark fixture rights and consent record

Store completed ASR records only in the ignored
`benchmarks/fixtures/private/asr/consent/` directory. Real-endpoint fixture
records use the same schema under
`benchmarks/fixtures/private/real-endpoint/consent/`. Never commit meeting
content, participant identity, contact details, audio, transcripts, questions,
or source documents.

## Required record

- Consent record ID: a non-secret stable identifier referenced by the private manifest.
- Fixture IDs covered: IDs only; do not paste content.
- Rights basis: exactly one of `public_license`, `employee_consent`, or `reconstructed_fixture`.
- Evidence date and evidence custodian.
- Revocation/expiry status and review date.
- SHA-256 of the retained evidence file.

## Acceptable evidence

- `public_license`: canonical HTTPS license URL, license ID, source revision, and retained license-text SHA-256 proving audio and transcript reuse is allowed.
- `employee_consent`: explicit written consent covering benchmark recording, transcription, local processing, retention, and deletion/revocation handling.
- `reconstructed_fixture`: an attestation that the fixture was newly performed from a non-sensitive synthetic script, identifies every performer, and includes their written consent.

Verbal approval, implied consent, an invented record ID, or a license that does not cover both source and intended use is insufficient. The importer copies only intake rows with an existing evidence record and never creates consent on the user's behalf.
