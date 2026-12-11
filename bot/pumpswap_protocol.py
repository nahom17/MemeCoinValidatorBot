"""Pinned official PumpSwap v2 constants; no runtime IDL reads or network access.

The fixture in tests/fixtures/pumpswap_v2_idl.json preserves the two selected
instruction definitions. IDL_SHA256 hashes the exact full fetched IDL bytes,
not the extracted fixture. Missing signer/writable flags in the IDL mean False.
Mayhem exclusion is bot policy, not an IDL property; no v1 fallback is defined.
"""

IDL_SOURCE_COMMIT = "e244b35ba70864c029411e81ed1bbd4dee4d2926"
IDL_SOURCE_URL = (
    "https://raw.githubusercontent.com/pump-fun/pump-public-docs/"
    "e244b35ba70864c029411e81ed1bbd4dee4d2926/idl/pump_amm.json"
)
IDL_SHA256 = "b7d8c57a4d9c4dd0109a9ab893052352333252d4eedced10ac091d4d66cab89b"

# Anchor sha256(b"global:<instruction_name>")[:8], verified against the IDL.
BUY_DISCRIMINATOR = bytes((194, 171, 28, 70, 104, 77, 91, 47))
SELL_DISCRIMINATOR = bytes((93, 246, 130, 60, 231, 233, 64, 178))

# Exact instruction order: (name, is_signer, is_writable), identical for both v2s.
SWAP_ACCOUNT_LAYOUT = (
    ("pool", False, True),
    ("user", True, True),
    ("global_config", False, False),
    ("base_mint", False, False),
    ("quote_mint", False, False),
    ("user_base_token_account", False, True),
    ("user_quote_token_account", False, True),
    ("pool_base_token_account", False, True),
    ("pool_quote_token_account", False, True),
    ("base_token_program", False, False),
    ("quote_token_program", False, False),
    ("system_program", False, False),
    ("user_volume_accumulator", False, True),
    ("fee_config", False, False),
    ("buyback_fee_recipient", False, True),
    ("event_authority", False, False),
    ("program", False, False),
)

# Base58 encoding of fee_config.pda.program.value in both selected instructions.
# fee_config seeds: [b"fee_config", bytes(PumpSwap program public key)].
PUMP_FEE_PROGRAM_ID = "pfeeUxB6jkeY1Hxd7CsFCAjcbHA9rWtchMGdZ6VojVZ"

# Separate official recipient source, pinned to the same commit as the IDL.
FEE_RECIPIENTS_SOURCE_URL = (
    "https://raw.githubusercontent.com/pump-fun/pump-public-docs/"
    "e244b35ba70864c029411e81ed1bbd4dee4d2926/docs/FEE_RECIPIENTS.md"
)
BUYBACK_FEE_RECIPIENTS = (
    "5YxQFdt3Tr9zJLvkFccqXVUwhdTWJQc1fFg2YPbxvxeD",
    "9M4giFFMxmFGXtc3feFzRai56WbBqehoSeRE5GK7gf7",
    "GXPFM2caqTtQYC2cJ5yJRi9VDkpsYZXzYdwYpGnLmtDL",
    "3BpXnfJaUTiwXnJNe7Ej1rcbzqTTQUvLShZaWazebsVR",
    "5cjcW9wExnJJiqgLjq7DEG75Pm6JBgE1hNv4B2vHXUW6",
    "EHAAiTxcdDwQ3U4bU6YcMsQGaekdzLS3B5SmYo46kJtL",
    "5eHhjP8JaYkz83CWwvGU2uMUXefd3AazWGx4gpcuEEYD",
    "A7hAgCzFw14fejgCp387JUJRMNyz4j89JKnhtKU8piqW",
)
