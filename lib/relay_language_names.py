"""The name a reader knows each translated language by, keyed by NLLB code.

Shared by lib/low_resource_translate.py, which labels each translated block,
and lib/relay_guest_profile.py, which names a guest's languages in its
instructions. It imports nothing, so the relay can load it where the name
"lib" resolves to another package (see relay_guest_profile's docstring), and
the relay's VPS deploy, which copies every lib/relay_*.py, carries it.
Every code in low_resource_translate.SUPPORTED_LANGUAGES has a name here.
"""

READER_NAMES = {
    "tum_Latn": "Chitumbuka",
    "nya_Latn": "Chichewa",
    "sna_Latn": "chiShona",
    "zul_Latn": "isiZulu",
    "xho_Latn": "isiXhosa",
    "afr_Latn": "Afrikaans",
    "sot_Latn": "Sesotho",
    "nso_Latn": "Sepedi",
    "tsn_Latn": "Setswana",
    "tso_Latn": "Xitsonga",
    "ssw_Latn": "siSwati",
}
