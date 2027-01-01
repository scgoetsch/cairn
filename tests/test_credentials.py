"""A write that holds an obvious credential is refused on every path, without showing it. The samples
are put together here so that no scanner takes this file for a leak."""

from __future__ import annotations

import os
from unittest import mock

from cairn import credentials

from .test_writer import WritableCase

RANDOM = "q7Zr2Lx9Vb4Nc8Km1Ws6Td3Yh5Gf0Jp7Qa2Re9Uo"
TOKEN = "gh" + "p_" + RANDOM[:36]
SAMPLES = {
    "a private key": "-----BEGIN OPENSSH " + "PRIVATE KEY-----\n" + RANDOM * 2,
    "an AWS access key": "AK" + "IA" + "Q7ZR2LX9VB4NC8KM",
    "a GitHub token": TOKEN,
    "a GitLab token": "gl" + "pat-" + RANDOM[:20],
    "an API key (sk-...)": "sk" + "-ant-api03-" + RANDOM,
    "a Slack token": "xo" + "xb-" + RANDOM,
    "a Google API key": "AI" + "za" + RANDOM[:35],
    "a Hugging Face token": "h" + "f_" + RANDOM[:34],
    "an npm token": "np" + "m_" + RANDOM[:36],
    "a Stripe key": "sk" + "_live_" + RANDOM[:24],
    "a Telegram bot token": "123456789:" + "AA" + RANDOM[:33],
    "a signed token (JWT)": "ey" + "J" + RANDOM[:20] + ".ey" + "J" + RANDOM[:20] + "." + RANDOM[:20],
    "a password in a URL": "postgres://app:" + "h7Gk2pQx@db.example.org/x",
    "a password or token": "API_KEY=" + RANDOM[:24],
}
HARMLESS = (
    "the token lacks the workflow scope", "password: see the vault", "set GITHUB_TOKEN first",
    "ghp_" + "x" * 36, "AKIA" + "0" * 16, "-----BEGIN RSA " + "PRIVATE KEY----- starts such a file",
    "postgres://user:password@localhost/db", "https://host:8080/a@b", "https://u:${PASS}@host/x",
    "token = process.env.GITHUB_TOKEN_V2_NAME", "secret=os.environ[NAME_1_OF_THE_KEY]",
    "token: workspace", "commit 1c796f6a02e247296227b8ee30c6cc0d8fb499ee", "sk-" + "a-long-hyphenated-name-without-digits",
)


class ShapesTest(WritableCase):
    def test_each_kind_is_known_and_lookalikes_are_not(self):
        for kind, text in SAMPLES.items():
            self.assertEqual(credentials.found(f"note: {text}\nend"), kind, kind)
        for text in HARMLESS:
            self.assertIsNone(credentials.found(text), text)

    def test_long_text_is_quick(self):
        import time
        start = time.perf_counter()
        for text in ("a" * 200_000, "token=" * 30_000, "x://" * 50_000, "-----BEGIN " * 20_000, "eyJ" * 60_000):
            credentials.found(text)
        self.assertLess(time.perf_counter() - start, 5)


class EveryPathTest(WritableCase):
    def refused(self, *argv):
        code, out, err = self.cli(*argv, "--actor", "alice")
        self.assertEqual(code, 2, argv)
        self.assertIn("seems to hold a GitHub token; nothing was written", err)
        self.assertNotIn(TOKEN, out + err)

    def test_all_write_verbs(self):
        a = self.new("fine")
        before = self.cli("export", "--events")[1]
        text = f"use {TOKEN} here"
        for argv in (("create", "--title", text), ("create", "--title", "t", "--description", text), ("q", text),
                     ("update", a, "--title", text), ("update", a, "--description", text),
                     ("update", a, "--design", text), ("update", a, "--notes", text),
                     ("update", a, "--append-notes", text), ("update", a, "--set-metadata", f"k={TOKEN}"),
                     ("note", a, text), ("comment", a, text), ("close", a, "--reason", text),
                     ("tag", a, TOKEN), ("remember", "--key", "k", text)):
            self.refused(*argv)
        self.w("remember", "--key", "k", "fine")
        self.refused("verify", "k", "--note", text)
        self.w("forget", "k")
        self.assertNotIn(TOKEN, self.cli("export", "--events")[1])
        self.assertTrue(self.cli("export", "--events")[1].startswith(before))

    def test_the_way_past_it_and_taking_it_out_again(self):
        with mock.patch.dict(os.environ, {"CAIRN_ALLOW_CREDENTIALS": "1"}):
            self.w("remember", "--key", "k", f"see {TOKEN}")
        self.w("remember", "--key", "k", "see the vault")
        self.assertEqual(self.cli("recall", "k")[1], "see the vault\n")
