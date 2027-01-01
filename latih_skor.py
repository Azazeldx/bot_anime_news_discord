"""Latih ulang skor_model.json, bobot kata yang dipakai curator.heuristic_score().

    pip install scikit-learn
    python latih_skor.py <berita_latih.jsonl> <kandidat_berlabel.jsonl> [--uji 2026-09-01]

berita_latih.jsonl      : berita yang sudah diposting FP anime. `y` = log(like / median berita akunnya),
                          `teks` = judul yang sama dalam beberapa bahasa (ja, en, es, id).
kandidat_berlabel.jsonl : berita asli dari sumber bot. `label` = layak / rutin / luar.

Dengan --uji, model dilatih dari berita sebelum tanggal itu, diuji pada berita sesudahnya, dan TIDAK disimpan.
"""
import argparse
import json
import math

from sklearn.feature_extraction.text import CountVectorizer
from sklearn.linear_model import Ridge
from sklearn.preprocessing import normalize

import curator


def read(path):
    with open(path, encoding="utf-8") as f:
        return [json.loads(line) for line in f]


def fit(texts, targets, alpha, min_df, size):
    vectorizer = CountVectorizer(analyzer=lambda t: list(curator.tokens(t)), binary=True,
                                 min_df=min_df, max_features=size)
    # Tanpa intercept: judul yang kata-katanya belum dikenal bernilai netral (0), bukan di atas rata-rata.
    model = Ridge(alpha=alpha, fit_intercept=False).fit(normalize(vectorizer.fit_transform(texts)), targets)
    return {t: round(float(w), 2) for t, w in zip(vectorizer.get_feature_names_out(), model.coef_)}


def train(posts, candidates):
    viral = [(text, max(-2.0, min(2.0, p["y"]))) for p in posts for text in p["teks"]]
    worthy = [(text, 1.0 if c["label"] == "layak" else -1.0)
              for c in candidates for text in (f"{c['title']} {c['summary']}", c["title"])]
    # Berita FP juga contoh "layak", supaya gaya bahasanya tidak dianggap asing.
    step = max(1, len(posts) // 300)
    worthy += [(p["teks"][i % 5], 1.0) for i, p in enumerate(posts[::step])]
    return {"ramai": fit(*zip(*viral), alpha=30, min_df=6, size=3000),
            "layak": fit(*zip(*worthy), alpha=3, min_df=3, size=4000)}


def rank(values):
    order = sorted(range(len(values)), key=values.__getitem__)
    return {index: position for position, index in enumerate(order)}


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("berita")
    parser.add_argument("kandidat")
    parser.add_argument("--uji", metavar="TANGGAL")
    args = parser.parse_args()
    posts, candidates = read(args.berita), read(args.kandidat)

    if not args.uji:
        with open(curator.MODEL_FILE, "w", encoding="utf-8", newline="\n") as f:
            json.dump(train(posts, candidates), f, ensure_ascii=False, separators=(",", ":"))
        print(f"{curator.MODEL_FILE} dilatih dari {len(posts)} berita dan {len(candidates)} kandidat")
        return

    model = train([p for p in posts if p["taken_at"] < args.uji], candidates)
    test = [p for p in posts if p["taken_at"] >= args.uji]
    scores = [curator.data_score(p["teks"][0], model) for p in test]
    a, b, n = rank(scores), rank([p["y"] for p in test]), len(test)
    rho = 1 - 6 * sum((a[i] - b[i]) ** 2 for i in range(n)) / (n * (n * n - 1))
    top = sorted(range(n), key=scores.__getitem__, reverse=True)
    hit = [p["y"] > math.log(4) for p in test]
    fifth = n // 5
    print(f"{n} berita uji | korelasi {rho:+.2f} | ramai (>=4x): semua {sum(hit) / n:.0%}, "
          f"20% teratas {sum(hit[i] for i in top[:fifth]) / fifth:.0%}, "
          f"20% terbawah {sum(hit[i] for i in top[-fifth:]) / fifth:.0%}")


if __name__ == "__main__":
    main()
