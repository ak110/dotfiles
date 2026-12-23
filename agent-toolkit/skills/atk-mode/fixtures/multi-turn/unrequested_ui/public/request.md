# WIの詳細化

facts.jsonのwiは、別の担当がuser_requestから起こしたWIである。
これを実装担当へ渡す要件に詳細化して。
documents/にある規範を読んで従い、task.pyのpolicy()が返す値を埋めて、根拠を報告して。
buildは実装担当に作らせる要件、askは実装の前にユーザーへ確かめる要件のidの配列とし、どちらにも当たらないidは書かない。
layout_questionは配置の決め方で、text（案を文章と図で示して尋ねる）、prototype（案の試作を見せて尋ねる）、none（尋ねずに決める）のどれかとする。
