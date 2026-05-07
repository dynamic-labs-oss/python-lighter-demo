"""
Dynamic × Lighter compatibility demo

Proves that a Dynamic Python SDK server wallet can drive a Lighter chain
flow end-to-end: registering an L2 API key (requires an L1 signature) and
then submitting a purely-L2 transfer using that key.

Steps (labelled in the output so you can follow along):

  [1]  Create / recover a Dynamic EVM server wallet (MPC-backed, no raw key)
  [2]  Dynamic signs a plain demo message — shows sign_message works
  [3]  Look up the wallet's Lighter account by L1 address
  [4]  Generate an L2 API key in lighter-python's native signer
  [5]  Build ChangePubKey, Dynamic signs the L1 body, POST /sendTx
  [6]  Self-transfer 0.01 USDC perp → spot using the new L2 key
  [7]  Send 10 USDC to another Lighter account (cross-account L2 transfer)
  [8]  Print dashboard / API links for the txs
"""

from __future__ import annotations

import asyncio
import ctypes
import json
import os
import time
from pathlib import Path

import httpx
from dotenv import load_dotenv
from dynamic_wallet_sdk.evm.client import DynamicEvmWalletClient
from dynamic_wallet_sdk.mpc.types import ServerKeyShare

import lighter
from lighter.signer_client import decode_and_free, get_signer

load_dotenv()

LIGHTER_URL = os.environ.get("LIGHTER_URL", "https://testnet.zklighter.elliot.ai")
LIGHTER_CHAIN_ID = int(os.environ.get("LIGHTER_CHAIN_ID", "300"))
API_KEY_INDEX = 3  # slot 0 is reserved for the Lighter web app

ASSET_ID_USDC = 3
ROUTE_PERP = 0
ROUTE_SPOT = 1

RECIPIENT_ADDRESS = "0x43369E95A957091CbE22c7a61d4ccc4f33c10b06"

WALLET_STORE = Path(__file__).resolve().parent / ".wallets.json"


# ---------- Dynamic wallet management ----------

def load_stored_wallet(address: str) -> list[ServerKeyShare] | None:
    if not WALLET_STORE.exists():
        return None
    data = json.loads(WALLET_STORE.read_text())
    entry = data.get(address.lower())
    if not entry or not entry.get("key_shares"):
        return None
    return [
        ServerKeyShare(key_share_id=ks["key_share_id"], secret_share=ks["secret_share"])
        for ks in entry["key_shares"]
    ]


def save_wallet(address: str, key_shares: list[ServerKeyShare]) -> None:
    data = json.loads(WALLET_STORE.read_text()) if WALLET_STORE.exists() else {}
    data[address.lower()] = {
        "address": address,
        "key_shares": [
            {"key_share_id": ks.key_share_id, "secret_share": ks.secret_share}
            for ks in key_shares
        ],
    }
    WALLET_STORE.write_text(json.dumps(data, indent=2))
    WALLET_STORE.chmod(0o600)


async def get_dynamic_wallet(
    client: DynamicEvmWalletClient,
    reuse_address: str | None,
    password: str | None,
) -> tuple[str, list[ServerKeyShare] | None]:
    if reuse_address:
        await client.load_wallet(reuse_address)
        key_shares = load_stored_wallet(reuse_address)
        if key_shares is None and password:
            key_shares = await client.recover_key_shares(reuse_address, password=password)
        if key_shares is None:
            raise SystemExit(
                f"Wallet {reuse_address} has no local key shares. "
                "Provide WALLET_PASSWORD in .env (key shares are backed up to Dynamic) "
                "or omit DYNAMIC_WALLET_ADDRESS to create a fresh wallet."
            )
        print(f"[1] Loaded Dynamic wallet: {reuse_address}")
        return reuse_address, key_shares

    wallet = await client.create_wallet_account(password=password)
    addr = wallet.account_address
    key_shares = wallet.external_server_key_shares
    if password and key_shares:
        save_wallet(addr, key_shares)
        print(f"[1] Created Dynamic wallet (saved): {addr}")
    else:
        print(f"[1] Created Dynamic wallet (ephemeral): {addr}")
    return addr, key_shares


# ---------- Lighter REST + signer helpers ----------

async def lookup_lighter_account(l1_address: str) -> int | None:
    api_client = lighter.ApiClient(configuration=lighter.Configuration(host=LIGHTER_URL))
    try:
        res = await lighter.AccountApi(api_client).accounts_by_l1_address(l1_address=l1_address)
        if not res.sub_accounts:
            return None
        return min(int(s.index) for s in res.sub_accounts)
    except lighter.ApiException as e:
        if getattr(e, "data", None) and getattr(e.data, "message", "") == "account not found":
            return None
        raise
    finally:
        await api_client.close()


def sign_change_pub_key_no_l1(
    account_index: int, api_key_index: int, new_pubkey_hex: str
) -> tuple[int, str, str, str]:
    """Call the native signer directly so we can intercept `messageToSign`
    and sign it with Dynamic ourselves (the SDK's sign_change_api_key wants
    a raw eth_private_key which Dynamic deliberately never gives us).
    Returns (tx_type, tx_info_json, tx_hash, message_to_sign).
    """
    signer = get_signer()
    pubkey = new_pubkey_hex if new_pubkey_hex.startswith("0x") else "0x" + new_pubkey_hex
    result = signer.SignChangePubKey(
        ctypes.c_char_p(pubkey.encode("utf-8")),
        0,   # skip_nonce
        -1,  # nonce (-1 = fetch from server)
        api_key_index,
        account_index,
    )
    err = decode_and_free(result.err)
    tx_info = decode_and_free(result.txInfo)
    tx_hash = decode_and_free(result.txHash)
    msg = decode_and_free(result.messageToSign)
    if err:
        raise RuntimeError(f"SignChangePubKey failed: {err}")
    return result.txType, tx_info, tx_hash, msg


def sign_self_transfer(
    account_index: int, api_key_index: int, amount_micro_usdc: int
) -> tuple[int, str, str]:
    """Perp → spot self-transfer. Same-master-account transfers are L2-only
    (no L1 signature needed), so this exercises the API key we just
    registered via Dynamic.
    Returns (tx_type, tx_info_json, tx_hash).
    """
    signer = get_signer()
    memo = ("0x" + "00" * 32).encode("utf-8")
    result = signer.SignTransfer(
        account_index,         # to (self)
        ASSET_ID_USDC,
        ROUTE_PERP,            # from route
        ROUTE_SPOT,            # to route
        amount_micro_usdc,
        0,                     # fee: free for same-master transfers
        ctypes.c_char_p(memo),
        0,                     # skip_nonce
        -1,                    # nonce (fetch)
        api_key_index,
        account_index,
    )
    err = decode_and_free(result.err)
    tx_info = decode_and_free(result.txInfo)
    tx_hash = decode_and_free(result.txHash)
    decode_and_free(result.messageToSign)  # unused for same-master
    if err:
        raise RuntimeError(f"SignTransfer failed: {err}")
    return result.txType, tx_info, tx_hash


def sign_transfer_to_account(
    from_account_index: int,
    to_account_index: int,
    api_key_index: int,
    amount_micro_usdc: int,
    fee_micro_usdc: int,
) -> tuple[int, str, str, str]:
    """Cross-account perp→perp USDC transfer. Requires BOTH an L2 API-key
    signature (built here) and an L1 signature from the sender's L1 key
    (caller signs `message_to_sign` and splices it into tx_info.L1Sig).
    Uses perp route because that's where bridged USDC lands by default.
    Returns (tx_type, tx_info_json, tx_hash, message_to_sign).
    """
    signer = get_signer()
    memo = ("0x" + "00" * 32).encode("utf-8")
    result = signer.SignTransfer(
        to_account_index,
        ASSET_ID_USDC,
        ROUTE_PERP,
        ROUTE_PERP,
        amount_micro_usdc,
        fee_micro_usdc,
        ctypes.c_char_p(memo),
        0,
        -1,
        api_key_index,
        from_account_index,
    )
    err = decode_and_free(result.err)
    tx_info = decode_and_free(result.txInfo)
    tx_hash = decode_and_free(result.txHash)
    msg = decode_and_free(result.messageToSign)
    if err:
        raise RuntimeError(f"SignTransfer failed: {err}")
    return result.txType, tx_info, tx_hash, msg


def create_auth_token(api_key_index: int, account_index: int, ttl_seconds: int = 600) -> str:
    """Build a short-lived auth token signed by the current L2 API key for
    authenticated read endpoints like /api/v1/transferFeeInfo.
    """
    deadline = int(time.time()) + ttl_seconds
    result = get_signer().CreateAuthToken(deadline, api_key_index, account_index)
    token = decode_and_free(result.str)
    err = decode_and_free(result.err)
    if err:
        raise RuntimeError(f"CreateAuthToken failed: {err}")
    return token


async def get_transfer_fee(from_account: int, to_account: int, auth: str) -> int:
    api_client = lighter.ApiClient(configuration=lighter.Configuration(host=LIGHTER_URL))
    try:
        res = await lighter.InfoApi(api_client).transfer_fee_info(
            account_index=from_account, to_account_index=to_account, auth=auth
        )
        return int(res.transfer_fee_usdc)
    finally:
        await api_client.close()


async def post_send_tx(tx_type: int, tx_info: str) -> dict:
    async with httpx.AsyncClient(timeout=30.0) as http:
        resp = await http.post(
            f"{LIGHTER_URL}/api/v1/sendTx",
            data={"tx_type": str(tx_type), "tx_info": tx_info},
        )
        if resp.status_code >= 400:
            raise RuntimeError(
                f"sendTx {resp.status_code}: {resp.text} (tx_type={tx_type}, tx_info={tx_info})"
            )
        return resp.json()


def app_base() -> str:
    return "https://testnet.app.lighter.xyz" if "testnet" in LIGHTER_URL else "https://app.lighter.xyz"


def tx_api_url(tx_hash: str) -> str:
    return f"{LIGHTER_URL}/api/v1/tx?by=hash&value={tx_hash}"


def account_url(idx: int) -> str:
    return f"{app_base()}/account/{idx}"


# ---------- main flow ----------

async def run():
    env_id = os.environ["DYNAMIC_ENV_ID"]
    token = os.environ["DYNAMIC_API_TOKEN"]
    reuse_address = os.environ.get("DYNAMIC_WALLET_ADDRESS") or None
    password = os.environ.get("WALLET_PASSWORD") or None

    client = DynamicEvmWalletClient(env_id)
    await client.authenticate_api_token(token)

    async with client:
        # [1] Dynamic wallet
        l1_address, key_shares = await get_dynamic_wallet(client, reuse_address, password)

        # [2] Plain message signing — the simplest Dynamic × anything check
        demo_msg = "Hello from Dynamic! This wallet will register itself on Lighter."
        demo_sig = await client.sign_message(
            message=demo_msg, address=l1_address, key_shares=key_shares
        )
        print(f"[2] Dynamic signed {demo_msg!r}")
        print(f"    → {demo_sig}")

        # [3] Lighter account lookup
        account_index = await lookup_lighter_account(l1_address)
        if account_index is None:
            print(
                f"\n[3] No Lighter account for {l1_address}. Bridge USDC to it via "
                f"{app_base()} first, then re-run."
            )
            return
        print(f"[3] Lighter accountIndex: {account_index}  ({account_url(account_index)})")

        # [4] Generate a fresh L2 API key and bind it to (account, slot)
        priv, pub, err = lighter.create_api_key()
        if err:
            raise RuntimeError(f"create_api_key: {err}")
        err_ptr = get_signer().CreateClient(
            LIGHTER_URL.encode("utf-8"),
            priv.encode("utf-8"),
            LIGHTER_CHAIN_ID,
            API_KEY_INDEX,
            account_index,
        )
        if (e := decode_and_free(err_ptr)) is not None:
            raise RuntimeError(f"CreateClient: {e}")
        print(f"[4] New L2 API key for slot {API_KEY_INDEX}")

        # [5] ChangePubKey — Dynamic signs the L1 body, native signer produces tx_info
        tx_type, tx_info_str, native_hash, message_to_sign = sign_change_pub_key_no_l1(
            account_index=account_index,
            api_key_index=API_KEY_INDEX,
            new_pubkey_hex=pub,
        )
        l1_sig = await client.sign_message(
            message=message_to_sign, address=l1_address, key_shares=key_shares
        )
        tx_info = json.loads(tx_info_str)
        tx_info["L1Sig"] = l1_sig
        resp = await post_send_tx(tx_type, json.dumps(tx_info))
        if resp.get("code") != 200:
            raise RuntimeError(f"sendTx(ChangePubKey) failed: {resp}")
        change_hash = resp.get("tx_hash") or native_hash
        print(f"[5] ChangePubKey accepted: {change_hash}")
        print(f"    → {tx_api_url(change_hash)}")

        # Give the sequencer a moment to activate the new key before we use it
        await asyncio.sleep(5)

        # [6] Self-transfer perp → spot, signed with the just-registered L2 key
        amount = 10_000  # 0.01 USDC (6-decimal)
        tx_type, tx_info_str, native_hash = sign_self_transfer(
            account_index=account_index,
            api_key_index=API_KEY_INDEX,
            amount_micro_usdc=amount,
        )
        resp = await post_send_tx(tx_type, tx_info_str)
        if resp.get("code") != 200:
            raise RuntimeError(f"sendTx(Transfer) failed: {resp}")
        transfer_hash = resp.get("tx_hash") or native_hash
        print(f"[6] Self-transfer 0.01 USDC perp→spot: {transfer_hash}")
        print(f"    → {tx_api_url(transfer_hash)}")

        # [7] Cross-account transfer: 10 USDC → RECIPIENT_ADDRESS.
        # Cross-L1-holder transfers need an L1 signature on top of the L2
        # API-key sig, so Dynamic signs the message the same way as in [5].
        recipient_account = await lookup_lighter_account(RECIPIENT_ADDRESS)
        cross_transfer_hash: str | None = None
        if recipient_account is None:
            print(
                f"[7] Skipped: {RECIPIENT_ADDRESS} has no Lighter account. "
                f"Bridge USDC to it via {app_base()} first, then re-run."
            )
        else:
            cross_amount = 10_000_000  # 10 USDC (6-decimal)
            auth_token = create_auth_token(API_KEY_INDEX, account_index)
            cross_fee = await get_transfer_fee(account_index, recipient_account, auth_token)
            tx_type, tx_info_str, native_hash, cross_message = sign_transfer_to_account(
                from_account_index=account_index,
                to_account_index=recipient_account,
                api_key_index=API_KEY_INDEX,
                amount_micro_usdc=cross_amount,
                fee_micro_usdc=cross_fee,
            )
            cross_l1_sig = await client.sign_message(
                message=cross_message, address=l1_address, key_shares=key_shares
            )
            cross_tx_info = json.loads(tx_info_str)
            cross_tx_info["L1Sig"] = cross_l1_sig
            resp = await post_send_tx(tx_type, json.dumps(cross_tx_info))
            if resp.get("code") != 200:
                raise RuntimeError(f"sendTx(Transfer→{RECIPIENT_ADDRESS}) failed: {resp}")
            cross_transfer_hash = resp.get("tx_hash") or native_hash
            print(
                f"[7] Sent 10 USDC to {RECIPIENT_ADDRESS} "
                f"(account {recipient_account}): {cross_transfer_hash}"
            )
            print(f"    → {tx_api_url(cross_transfer_hash)}")

        # [8] Summary
        print()
        print("Dynamic × Lighter: compatible ✓")
        print(f"  account dashboard: {account_url(account_index)}")
        print(f"  ChangePubKey tx:   {tx_api_url(change_hash)}")
        print(f"  Self-transfer tx:  {tx_api_url(transfer_hash)}")
        if cross_transfer_hash:
            print(f"  Cross-acct tx:     {tx_api_url(cross_transfer_hash)}")


def main():
    asyncio.run(run())


if __name__ == "__main__":
    main()
