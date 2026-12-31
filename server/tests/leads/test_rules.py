"""商机线索的纯逻辑：关键词、网站分类、同一条公告怎么认、日期、模型回话怎么读。照老系统 LeadRulesTests.cs 逐条翻的。"""
from __future__ import annotations

from datetime import date

import pytest

from app.modules.leads import rules
from app.tools.outbound import extract_text

TODAY = date(2026, 12, 30)


def test_keywords():
    assert rules.keywords("反应釜，高压釜、 加氢装置 ,反应釜,釜") == ["反应釜", "高压釜", "加氢装置"]
    assert "反应釜" in rules.keywords("")
    assert "反应釜" in rules.keywords(None)
    assert "反应釜" in rules.keywords("  ，, ")
    assert len(rules.keywords(",".join(f"关键词{i}" for i in range(1, 31)))) == rules.MAX_KEYWORDS
    assert len(rules.queries(["反应釜", "高压釜"])) == 2 * len(rules.KINDS)
    assert rules.queries(["反应釜"])[0] == ("反应釜", "反应釜 招标公告")


@pytest.mark.parametrize("host,kind,noise", [
    ("sthj.dongying.gov.cn", "official", False),
    ("www.njtech.edu.cn", "official", False),
    ("www.okcis.cn", "aggregator", False),
    ("gs.bidcenter.com.cn", "aggregator", False),
    ("www.gsei.com.cn", "other", False),
    ("www.1688.com", "other", True),
    ("www.51sole.com", "other", True),
    ("ai.so.com", "other", True),
])
def test_site_kind_and_noise(host, kind, noise):
    assert rules.site_kind(host) == kind
    assert rules.is_noise(host) == noise


def test_same_notice_is_recognised():
    # 同一条在两个转载站上：结尾的网站名不一样
    assert rules.title_key("白银有色集团股份有限公司供应链分公司-黄金公司高压釜采购项目招标公告") == \
        rules.title_key("白银有色集团股份有限公司供应链分公司-黄金公司高压釜采购项目招标公告 - 剑鱼标讯")
    assert rules.title_key("湘核新材2026年反应釜采购(第二次)采购公告") != rules.title_key("石英砂项目双锥反应釜采购项目[三次]采购公告")
    # 同一个地址，写法不同
    assert rules.id_of("https://www.okcis.cn/a/1.html") == rules.id_of("http://okcis.cn/a/1.html#top")
    assert rules.id_of("https://www.okcis.cn/a/1.html") != rules.id_of("https://www.okcis.cn/a/2.html")
    assert len(rules.id_of("https://www.okcis.cn/a/1.html")) == 13 and rules.id_of("https://x.cn/")[0] == "L"


def test_dates():
    assert rules.find_date("2026年12月3日 - 招标采购导航网招标公告公示栏目") == "2026-12-03"
    assert rules.find_date("公示期为 2026-12-09 至 2026-12-22") == "2026-12-09"
    assert rules.find_date("7天前 - 为保证此次审查工作的严肃性") == ""
    assert rules.find_date("2026年13月40日") == ""
    assert rules.too_old("2024-10-12", TODAY)
    assert not rules.too_old("2026-12-01", TODAY)
    assert not rules.too_old("", TODAY)


@pytest.mark.parametrize("url,expected", [
    # 政府网站常见的几种地址
    ("http://www.zhangzhou.gov.cn/cms/html/zzsrmzf/2016-03-21/1234567.html", "2016-03-21"),
    ("https://sthjj.dongying.gov.cn/art/2026/12/3/art_1234_567890.html", "2026-12-03"),
    ("https://www.mee.gov.cn/xxgk/gs/201603/t20160321_333333.html", "2016-03-21"),
    ("https://www.njtech.edu.cn/2026/1205/c1234a56789/page.htm", "2026-12-05"),
    ("http://www.xinhuanet.com/2019-07/08/c_1124722933.htm", "2019-07-08"),
    ("https://ggzy.example.gov.cn/jyxx/20261211/abcd.html", "2026-12-11"),
    # 没有日期的、不像日期的、问号后面的、还没到的日子，都不认
    ("https://www.okcis.cn/a/1.html", ""),
    ("https://www.gd.gov.cn/content/post_4123456.html", ""),
    ("https://gs.bidcenter.com.cn/news-312345678-1.html", ""),
    ("https://x.gov.cn/info/1042/20261340.htm", ""),
    ("https://x.gov.cn/view.html?v=20160321", ""),
    ("https://x.gov.cn/2027/0301/a.html", ""),
    ("不是网址", ""),
])
def test_url_date(url, expected):
    assert rules.url_date(url, TODAY) == expected


def test_text_date():
    # 摘要开头是搜索引擎标的网页时间
    assert rules.text_date("反应釜采购公告", "2026年12月3日 - 开标时间2026年12月25日", "", TODAY) == "2026-12-03"
    assert rules.text_date("反应釜采购公告", "7天前 - 为保证此次审查工作的严肃性", "", TODAY) == "2026-12-23"
    assert rules.text_date("反应釜采购公告", "昨天 - 现对项目进行公示", "", TODAY) == "2026-12-29"
    assert rules.text_date("反应釜采购公告", "3小时前 - 现对项目进行公示", "", TODAY) == "2026-12-30"
    assert rules.text_date("反应釜采购公告", "10年前 - 现对项目进行公示", "", TODAY) == "2016-12-30"
    # 正文里的「三天前」不是网页的时间
    assert rules.text_date("反应釜采购公告", "该公司 3天前 发布了公告", "", TODAY) == ""
    # 模型给的日期：摘要里真有才认；它自己编的不认
    assert rules.text_date("环评公示", "公示期为 2026-12-09 至 2026-12-22", "2026-12-09", TODAY) == "2026-12-09"
    assert rules.text_date("环评公示", "现对项目环境影响评价信息进行二次公示", "2026-12-29", TODAY) == ""
    assert rules.text_date("环评公示", "漳州市环保局 2016年3月21日", "2026-12-29", TODAY) == "2016-03-21"
    # 只有以后的日期（截止日期）不算公告日期；有几个就取不晚于今天的最新一个
    assert rules.text_date("招标公告", "投标截止时间为2027年1月15日", "", TODAY) == ""
    assert rules.text_date("招标公告", "根据2019年1月1日施行的办法，现于2026年12月10日公告，截止2027年1月15日", "", TODAY) == "2026-12-10"
    # 「2个月前」「3周前」
    assert rules.text_date("公告", "2个月前 - 公示", None, TODAY) == "2026-10-30"
    assert rules.text_date("公告", "3周前 - 公示", None, TODAY) == "2026-12-09"


def test_title_year():
    assert rules.title_year("某某大学2019年度实验设备采购项目招标公告") == 2019
    assert rules.title_year("2023-2024年反应釜框架协议采购") == 2024
    assert rules.title_year("漳州常山美德化工有限公司年产高碘酸钠20吨、感光胶100吨、光敏剂2吨项目环境影响评价信息二次公示") == 0
    assert rules.title_year("2000年产量的统计") == 0          # 「2000年产…」不当年份
    assert rules.title_year("年产2000吨聚合装置环评公示") == 0


def test_guess_without_opening_the_page():
    # 用户发来的那一条：网址里没日期、摘要里没日期、模型也没给 → 没认出来（by 是空的，交给 service 去打开原文）
    g = rules.guess_date("https://www.zhangzhou.gov.cn/cms/siteresource/article.shtml?id=60461",
                         "漳州常山美德化工有限公司年产高碘酸钠20吨、感光胶100吨、光敏剂2吨项目环境影响评价信息二次公示 - 公众参与信息公示",
                         "现将项目环境影响评价的有关信息予以公示", "", TODAY)
    assert (g.date, g.by) == ("", "")
    # 网址里有日期的，以网址为准：摘要开头标着「7天前」也不信
    g = rules.guess_date("http://www.zhangzhou.gov.cn/cms/html/zzsrmzf/2016-03-21/1234567.html", "环评二次公示", "7天前 - 现予以公示",
                         "2026-12-23", TODAY)
    assert (g.date, g.by) == ("2016-03-21", "url")
    assert rules.too_old(g.date, TODAY)
    # 标题写着前年或更早的年份：按那一年算，太早
    g = rules.guess_date("https://www.okcis.cn/a/1.html", "某某公司2023年度反应釜采购中标公告", "5天前 - 中标人", "", TODAY)
    assert g.by == "title"
    assert rules.too_old(g.date, TODAY)
    # 去年、今年的年份不靠标题判，看摘要
    g = rules.guess_date("https://www.okcis.cn/a/1.html", "某某大学2025年设备更新项目采购公告", "2026年12月20日 - 采购反应釜", "", TODAY)
    assert (g.date, g.by) == ("2026-12-20", "text")
    assert not rules.too_old(g.date, TODAY)


def test_page_date():
    pd = rules.page_date
    # 政府网站统一写的发布时间
    assert pd('<html><head><meta name="PubDate" content="2016-03-21 10:22"><meta name="keywords" content="2026-12-01"></head></html>',
              "最新公告 2026-12-28", TODAY) == "2016-03-21"
    assert pd("<meta content='2026-12-08T09:00:00+08:00' property='article:published_time'/>", "", TODAY) == "2026-12-08"
    # 漳州市政府网站真是这么写的：大写的 META、content 在前、日期用长横线隔开
    assert pd('<META content="2026—12—21 10:08" name="PubDate">', "", TODAY) == "2026-12-21"
    # 正文里「发布时间：」后面的
    assert pd("", "漳州常山美德化工项目二次公示\n发布时间：2016-03-21 来源：市环保局\n最新公告 2026-12-28", TODAY) == "2016-03-21"
    assert pd("", "反应釜采购公告\n日期：2026年12月11日 | 浏览次数：35\n开标时间：2027-01-05", TODAY) == "2026-12-11"
    # 「开标时间」「截止日期」不是发布日期；有近的日期又说不清哪个是，就不猜
    assert pd("", "反应釜采购公告\n开标时间：2026-12-25\n截止日期：2026-12-20", TODAY) == ""
    # 正文里的日期全都太早：就是旧网页，取最新的那个
    assert pd("", "公示期为2016年3月21日至2016年4月1日。联系人：林工", TODAY) == "2016-04-01"
    # 给搜索引擎看的那段说明里的发布时间，比正文里含糊的「日期：」可信。
    # pxlihua.com 一条 2013 年的招标公告真是这样：「日期：」后面填的是打开网页的那一刻
    ld = ('<script type="application/ld+json">{"@type":"NewsArticle",\n  "datePublished": "2013-08-28T14:28:40+08:00",\n'
          '  "dateModified": "2013-08-28T14:28:40+08:00"}</script>')
    old = ("石脑油加氢装置用催化剂等采购招标公告\n日期：2026-12-30 11:34\n发售时间：2013年8月28日-2013年9月6日9:30-17:00时\n"
           "投标文件递交截止时间：2013年9月18日9:00时整")
    assert pd(ld, old, TODAY) == "2013-08-28"
    # 没有那段说明也拦得住：网页说的日期是近的，正文里别的日期却全都早了一年以上，按正文里最新的算
    assert pd("", old, TODAY) == "2013-09-18"
    # 多年以后才转载的：网页标的是转载那天，正文里全是当年的日期
    assert pd('<meta name="PubDate" content="2026-12-20">',
              "发售时间：2013年8月28日-2013年9月6日\n投标文件递交截止时间：2013年9月18日9:00时整", TODAY) == "2013-09-18"
    # 真的新公告不受影响：正文里有近的或者以后的日期（哪怕还提到几年前的）
    assert pd("", "反应釜采购公告\n日期：2026-12-30 11:34\n近三年（2023年1月1日以来）业绩\n报名时间：2027年1月4日至2027年1月8日", TODAY) == "2026-12-30"
    assert pd("", "环评受理公示\n发布时间：2026-12-20\n依据2021年1月1日起施行的名录\n公示期：2026年12月20日至2026年12月26日", TODAY) == "2026-12-20"
    # 「发布时间」和「日期」都有，先认说得明白的那个
    assert pd("", "日期：2026-12-30\n发布时间：2026-12-08\n开标时间：2027-01-05", TODAY) == "2026-12-08"
    # 论坛的帖子（eiafans.com 真是这样）：认楼主「发表于」的时间；页脚印的「现在几点」不算
    post = ('<em id="authorposton4930377">发表于 2020-9-24 17:27</em><p>公示内容</p><em id="authorposton4937343">发表于 2020-10-8 17:44</em>'
            '<p class="xs0">GMT+8, 2026-12-30 12:22</p>')
    assert pd(post, "发表于 2020-9-24 17:27\n公示内容\n发表于 2020-10-8 17:44\nGMT+8, 2026-12-30 12:22", TODAY) == "2020-09-24"
    # 近几天的帖子，日期藏在 title 里
    assert pd('<em id="authorposton1">发表于 <span title="2026-12-28 10:00:00">前天&nbsp;10:00</span></em>',
              "发表于 前天 10:00\nGMT+8, 2026-12-30 12:22", TODAY) == "2026-12-28"
    # 网页里夹带的数据写的发布时间（剑鱼标讯真是这样），引号带不带反斜杠都认
    assert pd('<script>{"projectperiod":"交货期：2026-12-18之前","publishtime":"2026-12-04"}</script>', "交货期：2026-12-18之前", TODAY) == "2026-12-04"
    assert pd('<script>x="{\\"publishtime\\":\\"2026-12-04\\"}"</script>', "", TODAY) == "2026-12-04"
    # 整篇正文包在 form 里的网站（华侨大学土木工程学院真是这样）：先去掉 form 这层壳再抽正文
    wrapped = ('<body><form name="_newscontent_fromname"><h1>污水中试系统租赁服务项目采购信息公告</h1>'
               '<DIV class="time">发布日期：2026-12-24点击：[3]</DIV><p>报名时间 2026.12.25-2026.12.29</p></form></body>')
    assert pd(wrapped, extract_text(wrapped)[1], TODAY) == ""
    assert pd(wrapped, extract_text(rules.unwrap(wrapped))[1], TODAY) == "2026-12-24"
    # 什么日期都没有（要登录的页面、脚本画出来的页面）
    assert pd("<html><body>请登录</body></html>", "请登录", TODAY) == ""
    assert pd(None, None, TODAY) == ""


# 都是用户 2026-12-30 从服务器贴回来的清单里真出现过的
@pytest.mark.parametrize("url,title,listing", [
    # 栏目页、汇总页、只有单位名字的页面
    ("https://www.yfbzb.com/zbzt/129/28/", "新疆石化招标采购网-中国石化新疆公司物资采购网", True),
    ("https://www.yfbzb.com/zbzt/129/2081/", "上海石化招标采购网-中国石化上海公司物资采购网", True),
    ("https://www.okcis.cn/syzz_pro/", "实验装置招标_实验装置招标采购公告", True),
    ("https://sc.bidcenter.com.cn/zhaobiao/zbkeyw-17504-0-2-0.html", "四川试验机招标采购-四川招标网", True),
    ("https://gz.bidcenter.com.cn/gys/detail-94961.html", "贵州开磷息烽合成氨有限责任公司-贵州招标网-招标公告", True),
    ("https://www.bibenet.com/sk3965x1000d140000f1", "山西省废气吸附装置招标-比比招标网", True),
    ("https://www.qianlima.com/gjxx/499864_24_4", "上海高压反应釜山东威海招标采购", True),
    ("https://www.qianlima.com/gjxx/504830_16_1", "江西实验用磁力反应釜驱动装置招标预告", True),
    ("https://xzspj.tangshan.gov.cn/index.php?a=show&c=index&catid=29&id=5718&m=content", "唐山市行政审批局", True),
    ("http://www.shenghongpec.com/gb2312/hbln/", "盛虹石化产业集团", True),
    ("https://www.example.gov.cn/", "某某市公共资源交易中心", True),
    ("https://www.example.gov.cn/zfcg/index.html", "采购公告", True),
    # 真的公告不能误伤
    ("https://www.eiafans.com/tid38952794/", "云南新泽兴人造板有限公司环保刨花板生产线项目环境影响评价信息二次公示", False),
    ("https://www.qianlima.com/bid-652784166.html", "拟对浙江梵天煦辉能源科技有限公司年产5GWh聚合物PACK包项目作出审批意见的公示", False),
    ("https://hb.bidcenter.com.cn/diqucontent-460265951-1.html", "点军区中试基地建设一期污水处理装置招标公告-湖北招标网", False),
    ("https://www.bibenet.com/zbgg120269084.html", "...有限责任公司1500万吨/年煤炭分质清洁高效转化示范项目", False),
    ("https://www.okcis.cn/20261112-n2-20261112165747403617.html", "反应釜采购公告-1", False),
    ("https://www.okcis.cn/newxiangmu-818370.html", "年产10万吨混合苯加氢项目", False),
    ("http://www.eiafans.com/forum.php?mod=viewthread&tid=1397571", "系列化聚芳醚酮树脂聚合中试项目一次公示 - 公示公告 - Eiafans.com", False),
    ("https://civil.hqu.edu.cn/info/1621/28281.htm", "污水中试系统租赁服务项目采购信息公告-华侨大学土木工程学院", False),
    ("https://www.chinazbzc.com/index/index/article/id/10856415", "超高压可控聚合反应装置采购公告_采购招标综合网 官网 官方", False),
    ("https://www.dowater.com/zhaobiao/2026-12-17/14194488.asp", "福建福海创生产三团队沸腾床渣油加氢装置油溶性缓蚀剂采购项目采购公告", False),
    ("https://www.pxlihua.com/pddetailthree/news/detail-985418.html", "锦州石化280万吨/年柴油加氢装置用催化剂国际招标", False),
    ("https://www.jianyu360.cn/article/bdprivate/SEEMiYodGhkfiYxNCM9Iw.html", "2026年大庆石化公司维修中心D化肥部合成装置氨气压缩机105J备件5项5件 - 剑鱼标讯", False),
    ("https://ggzy.example.gov.cn/jyxx/20261211/abcd.html", "某某市公共资源交易中心-实验反应釜采购公告", False),
    ("https://www.example.com/a/1.html", "新疆石化招标采购网-中国石化新疆公司物资采购网", True),
])
def test_listing_pages(url, title, listing):
    assert rules.is_listing(url, title) == listing


def test_instructions_for_the_model():
    # 说清楚公司做什么、哪几类不算，这几句是清单里那二十来条不相关的对应的
    for must in ("实验室和中试", "汇总页", "催化剂", "检修", "射线装置", "加氢站"):
        assert must in rules.JUDGE_SYSTEM


def test_model_reply():
    reply = ('好的：\n[{"n":1,"type":"tender","buyer":"南京工业大学","item":"反应釜","region":"江苏南京","date":"2026年12月2日","budget":""},'
             '{"n":"2","type":"none"},{"n":3,"type":"EIA","buyer":"漳州常山美德化工有限公司"},{"n":9,"type":"tender"},'
             '{"n":1,"type":"award"},{"n":4,"type":"别的"}]')
    v = rules.parse_verdicts(reply, 5)
    assert len(v) == 3                       # 编号超出的、重复的、种类不认识的不要
    assert v[0].type == "tender"
    assert v[0].buyer == "南京工业大学"
    assert v[0].date == "2026-12-02"
    assert v[1].type == "none"
    assert v[2].type == "eia"
    assert rules.parse_verdicts("我看了一下，这些都不是", 5) == []
    assert rules.parse_verdicts('[{"n":1,', 5) == []
    assert rules.parse_verdicts(None, 5) == []
    # 模型把想的过程也写出来了：去掉再读
    assert [x.n for x in rules.parse_verdicts('<think>先看 [1]…</think>[{"n":2,"type":"plan"}]', 5)] == [2]
    assert "一共 2 条" in rules.judge_prompt([rules.Candidate(1, "a", "x.gov.cn", "s"), rules.Candidate(2, "b", "y.cn", "t")])


def test_host_and_clip():
    assert rules.host_of("https://WWW.Okcis.cn/a/1.html") == "www.okcis.cn"
    assert rules.host_of("ftp://x.cn/a") == "" and rules.host_of("不是网址") == ""
    assert rules.clip("  a \n b  ", 10) == "a b" and rules.clip("一二三四五", 3) == "一二三…"
