# 第三者のソフトウェアの表示

KiriCompass 自体のライセンスは [LICENSE](LICENSE) (MIT)。
ほかのプロジェクトから移植したコードと、その著作権表示・ライセンスを以下に示す。

## tsshogi

- 使っている箇所: `kifudb/ki2.py` の方向修飾 (左・右・直・上・引・寄) の判定。
  tsshogi の `getDirectionModifier` (`src/text.ts`) を Python に移植した。
- 配布元: https://github.com/sunfish-shogi/tsshogi
- ライセンス: MIT License

```
MIT License

Copyright (c) 2023 Kubo, Ryosuke

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

## 参考にしたもの (コードは含まない)

- KIF の棋譜コメントの評価値・読み筋の記法 (`kifudb/kif.py`): ShogiHome (MIT, Kubo Ryosuke) の
  `src/common/record/comment.ts` を参考に、各ソフトの記法に合わせて独自に書いた。
- 升の番号と 16 bit の指し手の形式 (`kifudb/board.py`): cshogi と同じ形にしてある (互換のため。cshogi のコードは含まず、依存もしない)。

## 任意の依存

- [certifi](https://github.com/certifi/python-certifi) (MPL-2.0): 入っていれば TLS の検証に使う (`kifudb/floodgate.py`)。
  リポジトリには含まない。
