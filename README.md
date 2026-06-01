# book_to_obsidian.py

PDF/EPUB 교재를 챕터별 Obsidian Markdown으로 나누고, 이미지 파일을 함께 복사/추출하는 도구입니다.

## 설치

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
```

## 기본 사용

```bash
.venv/bin/python book_to_obsidian.py "/path/to/book.epub" --list-chapters
.venv/bin/python book_to_obsidian.py "/path/to/book.epub" --chapters 1-3 --out output --overwrite
```

PDF도 같은 방식으로 실행합니다.

```bash
.venv/bin/python book_to_obsidian.py "/path/to/book.pdf" --chapters 1 --out output --overwrite
```

## API 없이 번역 준비

기본 번역 backend는 `jobs`입니다. API를 호출하지 않고 chunk 원문과 prompt만 만듭니다.

```bash
.venv/bin/python book_to_obsidian.py "/path/to/book.epub" \
  --chapters 1 \
  --out output \
  --translate ko \
  --translation-backend jobs \
  --overwrite
```

결과:

- `output/*.md`: 원문 Markdown
- `output/images/`: 이미지
- `output/_translation_jobs/<chapter>/001.prompt.md`: Codex/Claude Code에 넣을 번역 prompt
- `output/_translation_jobs/<chapter>/001.ko.md`: 번역 결과를 저장할 위치

모든 `*.ko.md` chunk가 채워진 뒤 같은 명령을 다시 실행하면 `output/ko/<chapter>.md`로 조립합니다.

## Codex/Claude Code로 자동 번역

로컬 CLI를 이용해 API 키 없이 실행합니다.

```bash
.venv/bin/python book_to_obsidian.py "/path/to/book.epub" \
  --chapters 1 \
  --out output \
  --translate ko \
  --translation-backend codex \
  --overwrite
```

```bash
.venv/bin/python book_to_obsidian.py "/path/to/book.epub" \
  --chapters 1 \
  --out output \
  --translate ko \
  --translation-backend claude \
  --overwrite
```

긴 장은 여러 chunk로 나누어 순차 번역합니다. `--translation-chunk-chars 5000`처럼 chunk 크기를 조절할 수 있습니다.
