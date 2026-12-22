# 配布手順

公式配布は Windows x64 用の FDD ZIP です。ランタイムやインストーラーを同梱せず、自動インストールも行いません。

## 必要環境

この版の実行には **Microsoft .NET Desktop Runtime 10 x64 の外部インストールが必要**です。[Microsoft 公式ダウンロード](https://dotnet.microsoft.com/en-us/download/dotnet/10.0)の「.NET Desktop Runtime」から取得してください。通常の .NET Runtime のみでは不足します。実行に SDK や Python は不要です。

| 版 | 必要ランタイム |
| --- | --- |
| v1.0.4 | .NET Desktop Runtime 10 x64 |
| v1.0.3 | .NET Desktop Runtime 8 x64 |

v1.0.3 は互換版として提供します。v1.0.4 の次回更新時に公開停止予定です。

## ビルド

Windows、.NET SDK 10、Python 3.10 以降を使用します。`global.json` は安定版 10.0 系 SDK を選択します。

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\Publish-Distributions.ps1
```

`-Profiles fdd` も指定できます。同名の出力が存在する場合、処理は停止します。

出力先:

- `dist\CrosshairOverlayTool-v1.0.4-win-x64-fdd\`
- `dist\CrosshairOverlayTool-v1.0.4-win-x64-fdd.zip`
- `dist\CrosshairOverlayTool-v1.0.4-win-x64-fdd.zip.sha256`

配布スクリプトは FDD の構成と必要ランタイムを確認し、アプリ・起動用コードのライセンスと案内文書を同梱します。`DebugType=None`、`DebugSymbols=false`、決定的ビルド、`PathMap` を使用します。

## ローカル設定

ビルド補助ツールの設定ファイルを `%LocalAppData%\CrosslineCursor\public-privacy-rules.json` に用意してください。`forbidden_literals` と `permitted_emails` に、それぞれ検査項目と許可アドレスの配列を指定します。設定ファイルはリポジトリ外で管理します。`-PrivacyRulesPath` で別のファイルも指定できます。

設定の不備や検査エラーがある場合は処理を停止します。検査は履歴、ソース、出力フォルダ、ZIP に適用されます。

## 配布

バージョンの管理元は `CrosshairOverlayTool.csproj` の `<Version>` です。コミットを確定してビルドし、製品バージョン内のコミット ID とタグの対応を確認します。

GitHub Release には FDD ZIP と SHA-256 を添付し、必要ランタイムと起動方法を案内します。ZIP を取得してチェックサム、版番号、内容を確認してください。GitHub が自動生成するソースアーカイブは開発用です。

## 更新と確認

起動中の旧版を終了し、新しいフォルダの EXE を起動します。DLL とライセンス文書を同じフォルダに保持してください。設定ファイルとスタートアップ登録名は版をまたいで共通です。

```powershell
dotnet run --project .\tests\InputRegression\InputRegression.csproj -c Release
Get-FileHash .\dist\CrosshairOverlayTool-v1.0.4-win-x64-fdd.zip -Algorithm SHA256
```

アプリは [MIT License](LICENSE) です。第三者コンポーネントの条件は [THIRD-PARTY-NOTICES.md](THIRD-PARTY-NOTICES.md) と ZIP 内の `licenses` を参照してください。未署名のため、セキュリティ製品に警告される場合があります。
