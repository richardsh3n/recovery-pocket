# Recovery Pocket 本地仪表盘

Python 3.10 或以上，使用标准库。生成的 HTML 可以直接在浏览器打开。

```sh
python3 LocalDashboard/dashboard.py --demo --output /tmp/recovery-pocket-demo.html
python3 LocalDashboard/dashboard.py --export "/path/to/export.zip" \
  --output "/path/to/private/recovery-pocket.html" --max-hr 190
```

在 iPhone 的「健康」App 打开头像并选择「导出所有健康数据」。程序可直接读取导出的 ZIP，也接受解压后的 `export.xml`。这里的 190 是命令示例，请填自己的最大心率，或用 `--age` 启用年龄估算。静息心率可从导出自动读取，也可用 `--rest-hr` 指定负荷计算用的个人值。可用 `--date YYYY-MM-DD` 回看历史，`--timezone` 指定日界，`--source` 指定心率与睡眠来源。默认每种指标选记录最多的单一来源。HTML 含个人指标摘要，建议保存在仓库外。

## 算法口径

- 负荷以储备心率的 50%、60%、70%、80% 和 90% 划分。相邻采样默认最多插值 120 秒，跨区间与跨午夜分别分摊。低于 50% 的覆盖分钟单列，其余五区按 1、2、4、8、15 加权。用 `21 × (1 − exp(−0.012 × 加权分钟))` 映射到 0–21。系数为实验参数。
- 恢复参考用主睡眠期间的 **SDNN** 和当天静息心率，分别与各自之前 30 个日历日的加权基线比较。每项需至少 7 个历史日。HRV 和静息心率的偏差统一成标准差单位，并限制在 ±3。权重为 55%、30% 和 15%，第三项是睡眠时长相对于个人目标的缺口。恢复参考使用自定义评分，颜色仅表明相对个人参考的区间。
- 长期面板汇总 VO₂ max、静息心率、SDNN、入睡和醒来规律性，以及已覆盖的高强度分钟。规律性以落在个人典型时间前后 30 分钟的比例表示。周高强度分钟按 30 天内记录到的分钟折算，并显示有覆盖的天数。生理年龄和衰老速度需要另外验证换算模型。
- 教练默认在本地生成可核对的观察。主动使用 `--gemini` 并设置 `GEMINI_API_KEY` 时，候选指标摘要会发送给 Google Gemini，由模型选择一条。调用失败时回到本地解读。密钥从环境变量读取。

```sh
python3 -m unittest discover -s LocalDashboard -v
```

- [Apple 健康导出](https://support.apple.com/guide/iphone/share-your-health-data-iph5ede58c3d/ios)
- [Apple HealthKit 的 SDNN 定义](https://developer.apple.com/documentation/healthkit/hkquantitytypeidentifier/heartratevariabilitysdnn)
- [WHOOP 长期面板公开口径](https://support.whoop.com/s/article/Healthspan-WHOOP-Age-Pace-of-Aging-Guide?language=en_US)
