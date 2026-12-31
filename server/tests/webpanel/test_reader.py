"""阅读模式：找正文、拆块（PreviewTests.cs 的 WebReaderTests，加上几个边角）。"""
import time

from app.modules.webpanel import reader

BASE = "https://example.org/news/a.html"
ARTICLE = """
<html><head><title>镍基合金对比 - 腐蚀网</title><meta property="og:site_name" content="腐蚀网"></head>
<body><nav><a href="/">首页</a><a href="/x">栏目</a></nav>
<div class="sidebar">热门推荐 很多很多链接文字 很多很多链接文字</div>
<div class="article-content">
  <h1>镍基合金对比</h1>
  <p>盐酸是最难对付的还原性酸之一，大多数不锈钢在其中都会快速腐蚀，这里对比几种常用镍基合金的表现。</p>
  <p>C276 在稀盐酸、温度不超过 60 ℃ 时腐蚀速率低于 0.1 mm/a，属于耐蚀级别。<script>alert(1)</script></p>
  <h2>腐蚀速率</h2>
  <table><tr><th>合金</th><th>5% 60℃</th></tr><tr><td>C276</td><td>0.08</td></tr></table>
  <img src="/img/chart.png" alt="速率图">
  <img src="/pixel.gif" width="1" height="1">
  <ul><li>B-3 更耐浓盐酸</li><li>钽材最贵</li></ul>
  <div style="display:none">隐藏的广告</div>
</div>
<footer>版权所有</footer></body></html>
"""


def test_picks_the_article_and_drops_chrome():
    a = reader.read(ARTICLE, BASE)
    assert (a.title, a.site) == ("镍基合金对比", "腐蚀网")
    everything = " ".join(b.text or "" for b in a.blocks)
    assert not any(x in everything for x in ("首页", "版权", "alert", "隐藏"))
    assert any(b.type == "heading" and b.text == "腐蚀速率" and b.level == 2 for b in a.blocks)
    table, = [b for b in a.blocks if b.type == "table"]
    assert table.rows[1] == ["C276", "0.08"]
    img, = [b for b in a.blocks if b.type == "image"]
    assert img.src == "https://example.org/img/chart.png" and img.text == "速率图"
    assert sum(b.type == "li" for b in a.blocks) == 2
    md = reader.to_markdown(a, BASE)
    assert "| 合金 | 5% 60℃ |\n| --- | --- |\n| C276 | 0.08 |" in md and md.startswith(f"# 镍基合金对比\n\n来源：{BASE}\n\n")


def test_falls_back_to_body_when_nothing_looks_like_an_article():
    a = reader.read("<html><body><p>只有一段话，没有正文容器。</p></body></html>", BASE)
    assert a.title == "example.org" and len(a.blocks) == 1


def test_code_quote_layout_table_and_script_urls():
    a = reader.read("""<body><pre>a &lt; b
  c</pre><blockquote><p>引一句</p></blockquote><table><tr><td>第一行</td></tr><tr><td>第二行</td></tr></table>
  <img src="javascript:alert(1)"><img src="data:image/png;base64,xx" data-src="//cdn.example.org/b.png"></body>""", BASE)
    assert [(b.type, b.text) for b in a.blocks] == [
        ("code", "a < b\n  c"), ("quote", "引一句"), ("p", "第一行"), ("p", "第二行"), ("image", "")]
    assert a.blocks[-1].src == "https://cdn.example.org/b.png"


def test_hostile_pages_do_not_hang():
    """几十万个没有收尾的标签：普通写法的正则会算上几小时，而且算的时候整个后端都停着。"""
    n = 200_000
    start = time.perf_counter()
    for page in ("<form>" * n, "<!--" * n, "<" * n * 3, "<title>" * n, "<a>" * n, "<p " + "a" * n * 3 + ">", "<div class=content>" * n,
                 "<meta " + "x " * n + ">"):
        reader.read(page, BASE)
    assert time.perf_counter() - start < 20
