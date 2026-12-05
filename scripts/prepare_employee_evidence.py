"""Extract published Chinese employee queries and independently cited articles for retrieval evaluation."""

import argparse
import hashlib
import json
import re
import unicodedata
from difflib import SequenceMatcher
from html.parser import HTMLParser
from pathlib import Path

import pymupdf

from scripts.prepare_retrieval_benchmark import DATA_FILES, DATA_REV, fetch

MANUAL = "https://hrss.jining.gov.cn/attach/0/01d72ac83d084fcaa5d5984125a834b3.pdf"
MANUAL_SHA = "c04eda3a4d35738a68e52923a0534194efc56329a006b8a48970f5acc2c69ad0"
QUESTIONS_SHA256 = "1c8769ac40f31777b537f7a6ebbf6792f5ba9f987d6118429a6c86f9aca60522"
HOTLINES = {
    "sz33": "https://hrss.suzhou.gov.cn/jsszhrss/zcwd/202402/14fb1cd8901c49e499f09384dd024569.shtml",
    "sz42": "https://hrss.suzhou.gov.cn/jsszhrss/zcwd/202501/b169da4494f9493586e25f73d402424c.shtml",
}
ARTICLE = r"第[一二三四五六七八九十百零〇]+条"


class Paragraphs(HTMLParser):
    def __init__(self):
        super().__init__()
        self.active = False
        self.parts = []
        self.paragraphs = []

    def handle_starttag(self, tag, attrs):
        if tag == "p":
            self.active = True
            self.parts = []

    def handle_data(self, data):
        if self.active:
            self.parts.append(data)

    def handle_endtag(self, tag):
        if tag == "p" and self.active:
            self.paragraphs.append("".join(self.parts).strip())
            self.active = False


def hotline_questions(directory):
    for issue, url in HOTLINES.items():
        path = directory / (issue + ".html")
        fetch(url, path)
        page = Paragraphs()
        page.feed(path.read_text(encoding="utf-8-sig"))
        for i, paragraph in enumerate(page.paragraphs):
            question = re.fullmatch(r"(\d+)[.．、]\s*(.+[？?])", paragraph)
            if not question:
                continue
            number, text = question.groups()
            if issue == "sz42" and number == "2":
                # The FAQ attributes the next-year rule to article 8 of the Ordinance.
                # The named ordinance's article 8 concerns disputes; omit the inconsistent label.
                continue
            answer = page.paragraphs[i + 1]
            if not answer.startswith("答"):
                continue
            citations = set(re.findall(r"《([^》]+)》(" + ARTICLE + ")", answer))
            if len(citations) == 1:
                law, article = citations.pop()
                yield f"{issue}-{number}", text, law, article, answer


def handbook_questions(path):
    with pymupdf.open(path) as pdf:
        # Printed questions start at PDF page 9; page 61 contains the last item.
        text = "\n".join(unicodedata.normalize("NFKC", p.get_text()) for p in pdf.pages(8, 61))
    text = re.sub(r"—\n(?:\d\n)+—", "", text)
    headings = list(re.finditer(r"(?m)^[ \t]*(\d+)\U001001b0", text))
    if [int(h[1]) for h in headings] != list(range(1, 69)):
        raise ValueError("Handbook question boundaries changed")
    for i, heading in enumerate(headings):
        end = headings[i + 1].start() if i + 1 < len(headings) else len(text)
        block = "".join(text[heading.end() : end].split())
        query, has_answer, rest = block.partition("答:")
        _, has_basis, basis = rest.partition("依据:")
        if not has_answer or not has_basis:
            continue
        titles = re.findall(r"«([^«»]+)»", basis)
        articles = re.findall(ARTICLE, basis)
        if len(titles) == len(articles) == 1:
            yield "jn-" + heading[1], query, titles[0], articles[0], rest


def prepare(directory, corpus, output):
    if hashlib.sha256(corpus.read_bytes()).hexdigest() != DATA_FILES["corpus.jsonl"]:
        raise ValueError("Expected the pinned LeCoQA article corpus")
    manual = directory / "jining.pdf"
    fetch(MANUAL, manual, MANUAL_SHA)
    articles = [json.loads(line) for line in corpus.read_text().splitlines() if line.strip()]
    by_title = {a["name"]: a for a in articles}
    questions = []
    families = set()

    def strip(text):
        return "".join(c for c in text if c.isalnum())

    overlap = {}
    for key, text, law, number, official_answer in [
        *handbook_questions(manual),
        *hotline_questions(directory),
    ]:
        matches = [
            by_title[t] for t in (law + number, "中华人民共和国" + law + number) if t in by_title
        ]
        if len(matches) != 1:
            continue
        article = matches[0]
        overlap[key] = (
            SequenceMatcher(None, strip(official_answer), strip(article["content"]), autojunk=False)
            .find_longest_match()
            .size
        )
        if overlap[key] < 8:
            raise ValueError(f"Official grounds and corpus article need manual review: {key}")
        family = re.sub(ARTICLE + "$", "", article["name"])
        families.add(family)
        questions.append(
            {"id": key, "query": text, "gold": [str(article["id"])], "primary_statute": family}
        )
    payload = json.dumps(questions, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    if hashlib.sha256(payload.encode()).hexdigest() != QUESTIONS_SHA256:
        raise ValueError(
            "The published employee question set changed; review the new source edition"
        )
    # Include every article from every cited instrument, including closely worded alternatives.
    documents = [a for a in articles if re.sub(ARTICLE + "$", "", a["name"]) in families]
    report = {
        "dataset": {
            "scope": "public employee policy FAQs, single explicit official citation, complete cited instruments",
            "source": {"jn": MANUAL, **HOTLINES},
            "article_corpus_revision": DATA_REV,
            "longest_shared_passage_chars": overlap,
            "excluded": {"sz42-2": "official citation and clause text disagree"},
        },
        "docs": documents,
        "questions": questions,
    }
    output.write_text(json.dumps(report, ensure_ascii=False))
    print(
        f"{len(questions)} employee questions, {len(families)} instruments, {len(documents)} articles"
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("corpus", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    prepare(args.directory, args.corpus, args.output)
