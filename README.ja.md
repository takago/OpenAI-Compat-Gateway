# OpenAI-Compat-Gateway

**OpenAI-Compat-Gatewayは，OpenAI互換APIとその派生・拡張APIを統合し，アクセスを管理する軽量なセルフホスト型APIゲートウェイです．** 複数のAIサーバを1つのURLにまとめ，APIキーによってクライアントごとのアクセスを制御します．

**統合（Integration）** は，OpenAI標準APIを複数のバックエンドにまたがってモデル単位で提供します．**パススルー（Passthrough）** は，指定した1台のバックエンドへ `/v1/` 以下のHTTPリクエストを透過中継します．vLLM，SGLang，Irodori-TTS-Server，Kokoro-FastAPIなどに対応する汎用的な構成で，バックエンド，公開モデル，音声・Realtimeプロファイル，APIキー，利用状況をWeb管理画面から管理できます．

[English README](README.md)

金沢工業大学 TAKAGO LABによる開発プロジェクトです．OpenAI公式の製品ではありません．


## 主な機能

- 複数のOpenAI互換バックエンドの統合，公開モデルIDの管理，APIキーによるアクセス制御．
- **音声プロファイル（Voices）**：公開音声IDとバックエンド音声IDの対応付け，発声スタイル等の追加パラメータの管理．通常のTTSとRealtimeで共通利用できます．
- **Realtime API（WebSocket版）**：VAD・STT・LLM・TTSを組み合わせた仮想モデルによる音声対話，テキスト対話，音声認識．Function Callingの基本機能と，内蔵ツール（時刻・計算・Web検索等）および外部MCPツールの自動実行に対応します．
- ブラウザ内蔵AECを利用するテスト対話画面と，日本語・英語の管理画面．

Realtimeのセットアップ，公式Python SDKおよびOpen WebUIからの利用方法，対応範囲は [Realtime・Voices利用ガイド](REALTIME.ja.md) を参照してください．WebRTCは未対応です．

## API Test（管理者向け）

管理画面の **API Test** タブから公開済みモデルを選択し，APIキーを入力せずに試せます．対象は Chat Completions，Transcriptions / Translations，Speech，Images（生成・編集・バリエーション），Videos（生成・状態・結果取得），Embeddings，Realtime です．詳細設定では追加JSONを指定できます．独自APIやキーの権限検証は対象外です．

管理者セッションとCSRFを検証した専用経路から通常のルーティングを共用します．公開 `/v1/` の認証は変わりません．利用状況では Administrator Test として集計します．生成結果や対話履歴はブラウザ内で一時的に扱います（動画ジョブの管理情報は既存の仕組みで保存）．

LLMの画像・音声・動画入力は `image_url`，`input_audio`，`video_url` を使用します．対応形式はモデル・バックエンドに依存します．マイク録音はブラウザ内で16 kHz・モノラル・16 bit PCM WAVに変換します．STTへのWebMファイル入力もWAVに変換します．動画ジョブは2秒間隔で状態を確認し，完了後に自動で動画を取得します．中止はブラウザ側の通信中止であり，上流の生成停止を保証しません．

## 2つのアクセス方式：統合とパススルー

APIキーには，OpenAI標準APIをモデル単位でまとめる**統合キー**と，指定した1台のバックエンドへ直接転送する**パススルーキー**があります．

| | 統合キー | パススルーキー |
|---|---|---|
| 転送先 | リクエストの公開モデルIDで決定 | キーに指定した1つのバックエンド |
| OpenAI標準エンドポイント | 利用可能なモデル・機能の範囲で利用 | 指定バックエンドが対応すれば利用可能 |
| **拡張エンドポイント** | **利用不可** | **利用可能**（上流サーバが対応する場合） |
| 設定する場所 | APIキー → 追加 → 統合キー | APIキー → 追加 → パススルーキー |

**パススルーキーを使うと，OpenAI標準APIに加え，指定したバックエンドが提供する拡張エンドポイントにもアクセスできます．** 例えばIrodori-TTSやKokoro-TTSの `GET /v1/audio/voices` は拡張エンドポイントです．パススルーキーを使えば，そのキーで指定したサーバからVoice一覧を取得できます．

```text
同じゲートウェイURL（/v1/...）
 ├─ 統合キー → 公開モデルIDで転送先を選択 → OpenAI標準API
 │                         例: POST /v1/audio/speech
 └─ パススルーキー → キーに登録されたバックエンドへ転送
                            例: GET /v1/audio/voices
                            例: POST /v1/audio/voices（Irodori）
                            例: POST /v1/audio/voices/combine（対応するKokoro）
```

パススルーキーの対象は，**種別を問わず登録済みの1つのバックエンド**です．Irodori，Kokoroのほか，vLLMやSGLangなどにも発行できます．1つのバックエンドに複数のパススルーキーを発行することもできます．このキーで制御するのは**アクセス先のバックエンド**であり，パススルー先の個別エンドポイントごとの権限は設定しません．

**この方式の利点**は，vLLM，SGLang，Irodori，Kokoroなどに新しい `/v1/` APIが追加された場合や，エンドポイント名が変更された場合でも，ゲートウェイのルーティング処理を改修する必要がないことです．ただし，クライアントは変更後のパスとリクエスト形式を使用する必要があります．バックエンドに存在しないAPIをゲートウェイが補完・変換するわけではありません．

## インストール

Linux（Ubuntu / Linux Mint等），Python 3（venv対応），Git，systemdを使用します．Ubuntu系では必要に応じて `sudo apt install git python3 python3-venv ca-certificates` を実行してください．

```bash
git clone https://github.com/takago/OpenAI-Compat-Gateway.git
cd OpenAI-Compat-Gateway
sudo ./install.sh
```

インストーラはRealtime，MCP，Trafilaturaを含む全実行時Python依存パッケージを導入し，systemdサービスを起動します．追加オプションは不要です．既存のデータベースは維持されます．サーバ側VADに必要なSilero ONNXモデルのみ別途配置してください（[手順](REALTIME.ja.md#更新とセットアップ)）．

標準サービスはOSのCA証明書ストアを使用します．独自CAを使用する場合はOSの信頼ストアに登録してください．

`http://127.0.0.1:8765/admin` にアクセスし，管理者パスワード（12文字以上）を設定します．外部公開時はHTTPSを使用してください．例えばCaddyでは次のように設定できます．

```caddyfile
ai.example.com {
    reverse_proxy 127.0.0.1:8765
}
```

この場合，クライアントのAPIベースURLは `https://ai.example.com/v1` です．

### Apacheで公開する場合

Apache 2.4.47以降では，既存のHTTPプロキシ設定に `upgrade=websocket` を追加すると，同一URLでRealtimeも利用できます．次はゲートウェイの既定HTTPポートへ直接転送する例です．既存の転送先がある場合は維持してください．

```apache
ProxyPass        /v1/ http://127.0.0.1:8765/v1/ upgrade=websocket
ProxyPassReverse /v1/ http://127.0.0.1:8765/v1/
```

```bash
sudo apache2ctl configtest
sudo systemctl reload apache2
```

管理画面のテスト対話を同じプロキシで公開する場合は `/admin/` 側もWebSocket Upgradeを許可してください．HTTPS上流を経由する構成例は[利用ガイド](REALTIME.ja.md)に記載しています．

## 初期設定

1. **バックエンド → 追加**：バックエンドIDと接続先URL（末尾 `/v1`）を登録します．Irodori，Kokoro，vLLMなども同じ方法で登録できます．
2. **モデル**：必要なモデルを自動取得または手動登録し，公開モデルIDと対応エンドポイントを設定します．Irodori・Kokoroもモデル一覧に表示できます．
3. **APIキー → 追加**：統合キーなら利用を許可する機能とモデルを，パススルーキーなら対象バックエンドを1つ指定します．
4. **APIキーをコピー**：発行時に表示されるキーをクライアントへ設定します．キーはハッシュ保存のため，全文を後から表示できません．

バックエンド・モデルタブには，統合に利用するOpenAI標準エンドポイントだけを表示します．独自エンドポイントは検出・登録せず，パススルーキーで `/v1/` 以下のAPIをそのまま中継します．APIキータブのライム色の「パススルー」バッジで区別できます．

上流サーバが別途認証を要求する場合は，バックエンド設定にその認証情報を登録します．ゲートウェイがクライアントへ発行するAPIキーとは別のものです．

### Realtime・ツールの設定

1. **Voices**：必要に応じて公開音声IDを登録します．
2. **Tools → Built-in Tools**：利用する内蔵ツールを設定・有効化します．Web検索にはSearXNGのベースURL（`/search` は付けない）を登録し，JSON出力を有効にしたSearXNGを使用します．
3. **Tools → External MCP Servers**：必要な外部MCPサーバを登録し，認証なしまたはAPIキー直接入力を選択して，ツール一覧を取得し実行を許可します．認証情報の変更に再起動は不要です．[MCP認証情報のバックアップ](REALTIME.ja.md#mcp認証情報のバックアップ)も参照してください．
4. **Realtime**：STT・LLM・TTS・音声を設定し，利用する内蔵ツールとMCPサーバを選択します．LLMはFunction Calling対応モデルを使用します．
5. **API Test → Realtime**：管理者用テスト対話で動作を確認します．外部クライアントではRealtimeモデルとWebSocket利用を許可した統合キーを使用します．

詳細は[利用ガイド](REALTIME.ja.md)を参照してください．

### APIキーの管理

「APIキー」タブでは，キー名，有効期限，有効・無効，権限，キーの再発行・削除を管理できます．「キー名」は管理用の名前，「キーID」は内部識別番号，「APIキー」は認証に使う秘密文字列です．

パススルーキーの発行だけで対象バックエンドへの中継が許可され，バックエンド側に別のON/OFF設定は不要です．キーを無効化・削除すれば利用を停止できます．バックエンドの種別を変更しても，キーは維持されます．

「利用状況」タブでは，統合キーとパススルーキーのリクエスト件数や応答開始時間を確認できます．

## APIの利用例

以下のURL・モデル名・キーは設定例です．実際のゲートウェイURL，バックエンドで提供するモデル名，発行したAPIキーに置き換えてください．

### 統合キー：OpenAI標準の音声生成

公開モデルIDを `irodori-tts` とした例です．統合キーでは，公開されている対応モデルを使用できます．

```bash
curl https://ai.example.com/v1/audio/speech \
  -H "Authorization: Bearer $STANDARD_KEY" \
  -H 'Content-Type: application/json' \
  -d '{"model":"irodori-tts","input":"こんにちは","voice":"hadou","response_format":"wav"}' \
  --output speech.wav
```

チャットや画像生成なども，それぞれ公開モデルIDを指定して従来どおり利用できます．

### パススルーキー：Irodori-TTSのVoice一覧・管理

Irodori-TTSバックエンドを選んで発行したパススルーキーで，そのサーバの拡張エンドポイントにアクセスします．

```bash
curl https://ai.example.com/v1/audio/voices \
  -H "Authorization: Bearer $IRODORI_KEY"
```

Voiceのアップロード・取得・更新・削除も，Irodori-TTS-Serverが提供するAPI形式で利用できます．同じパススルーキーで `POST /v1/audio/speech` にもアクセスできます．

### パススルーキー：vLLMのリランキングAPI

リランキング用モデルを起動し，`/v1/rerank` を提供しているvLLMバックエンドであれば，専用のパススルーキーを使って次のようにアクセスできます．ゲートウェイに `/v1/rerank` を登録する必要はなく，モデル名も変換されません．

```bash
curl https://ai.example.com/v1/rerank \
  -H "Authorization: Bearer $VLLM_KEY" \
  -H 'Content-Type: application/json' \
  -d '{"model":"your-upstream-reranker-model","query":"APIゲートウェイとは？","documents":["APIゲートウェイはリクエストを振り分けます．","今日は晴天です．"]}'
```

`model` はvLLMで実際に提供するモデル名へ変更してください．このAPIの利用可否はvLLMのバージョンとモデル構成に依存します．詳細は[vLLMの公式ドキュメント](https://docs.vllm.ai/en/latest/serving/openai_compatible_server/)を参照してください．

### パススルーキー：Kokoro-TTSのVoice一覧

Kokoro-TTSバックエンドを選んで発行したパススルーキーを使用します．

```bash
curl https://ai.example.com/v1/audio/voices \
  -H "Authorization: Bearer $KOKORO_KEY"
```

接続先のKokoro-FastAPIが対応していれば，`POST /v1/audio/voices/combine` などの拡張エンドポイントも利用できます．Kokoro固有のオプションは上流の実装に従います．

## 更新と運用

更新前にSQLiteデータベース `/var/lib/openai-compat-gateway/gateway.sqlite3` をバックアップし，次のコマンドで更新してください．既存のAPIキーと設定は自動移行の対象です．

```bash
git pull
sudo ./install.sh
sudo systemctl status openai-compat-gateway
sudo journalctl -u openai-compat-gateway -f
```

### セキュリティ上の注意

- **パススルーキーは指定バックエンドの `/v1/` 以下に広くアクセスできます．** Voiceの削除や，`/v1/` 以下に用意されたバックエンド固有の管理APIなども対象となり得ます．ゲートウェイはパススルー先の個別APIごとの許可・拒否を設定しないため，信頼できるクライアントにのみ渡してください．
- パススルーキーによる転送対象は `/v1/` 以下のHTTP APIです．WebSocketは対象外です．統合キーではゲートウェイの `/v1/realtime` を利用できます．
- リクエスト本文は既定で最大256 MiBです．転送前にサイズを確認し，レスポンスはストリーミング処理します．
- 管理画面の外部公開時はHTTPSとアクセス制限を利用してください．上流およびMCPの認証情報はSQLiteへ平文で保存され，DBバックアップにも含まれます．これらのファイルは厳重に保管してください．
- 自動テストはモック環境で実行されています．Irodori・Kokoroの実サーバとの動作確認は別途必要です．

## 謝辞

[Irodori-TTS-Server](https://github.com/Aratako/Irodori-TTS-Server) の開発者 **Aratakoさん**，および [Kokoro-FastAPI](https://github.com/remsky/Kokoro-FastAPI) の開発者 **remskyさんとコントリビューターの皆様** に感謝します．

## ライセンス

MIT License．Copyright (c) 2026 TAKAGO LAB．

## 管理画面の表示言語

管理画面は**日本語と英語**に対応しています．初回はブラウザの優先言語に合わせて表示し，右上の **JA / EN** でいつでも切り替えられます．選択した言語はブラウザに保存されます．APIの動作や登録情報は変更されません．

## 内蔵ツール（Realtime）

追加のパッケージ導入は不要です．管理画面の Tools → Built-in Tools の設定で各ツールを有効にし，Realtimeプロファイルで使用するツールを選択してください．既存プロファイルでは未選択，全ツールは初期無効です．

- `get_current_time`：既定 Asia/Tokyo，IANAタイムゾーン指定可．
- `get_calendar`：year，month（必須）．
- `calculate`：expression（Python形式，べき乗は **，三角関数はラジアン）．
- `web_search`：SearXNGのベースURL（例 http://searxng.local:8080）を登録し，JSON検索を使用．query，language，categories（カンマ区切り），time_range，max_resultsを指定可能．検索語は外部検索エンジンに送られます．
- `web_fetch`：urlを指定．TrafilaturaによるHTML本文抽出，またはプレーンテキスト取得．公開HTTP(S)の標準ポートのみ，内部IP・リダイレクト先の検査，DNS解決済みIPへの固定接続，最大5 MiB，最大12,000文字．圧縮レスポンス，PDF，JavaScript実行は非対応．

各ツールの「テスト」で保存済み設定を用いた単体実行が可能です（管理者のみ，無効設定でも試験可能）．SearXNG設定を保存してからテストしてください．Web本文抽出用のTrafilaturaは標準で導入されます．外部MCPサーバの認証情報も管理画面から設定できます．

### HTTPSと独自CA証明書

標準のsystemdサービスは `SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt` を設定します．研究室内の独自CAはOSの信頼ストアに登録してください．Web検索とWeb本文取得はPythonの標準SSLコンテキストを明示的に使用し，環境変数によるHTTPプロキシは使用しません．証明書検証とホスト名検証は有効のままです．

### TTSヨミフィルタ

「TTSヨミ」タブで変換プロファイルを登録・編集・複製できます．ルール，LLM，併用を選択し，LLM方式では登録済みチャットモデルと独立したReasoning Effortを指定します（既定 none）．LLMはSSEで呼び出し，既定2秒の総時間内に正常終了しなければ原文を使用します．辞書はプロファイル単位で `表記=読み` を1行ずつ登録します．

APIキー編集画面で登録済みプロファイルを選択します．標準キーは通常TTSとRealtimeを個別に選択できます．パススルーキーはPOSTの対象パスとトップレベルのJSONまたはmultipartのテキストフィールドを指定します．ファイルは変更しません．multipartで曖昧なフィールドや改行を含む変換結果は原文のまま中継します．既存のキー別設定は自動移行します．使用中のプロファイルは削除できません．共有プロファイルの変更は次のHTTPリクエストから反映されます（Realtimeは再接続が必要）．

API TestのTTS内の「ヨミ変換のみ」で登録済みプロファイルを選び，変換結果，総時間，最初の推論・回答データ受信時間，受信文字数，原文へのフォールバックを確認できます．「音声生成」で変換と音声合成を一括実行できます．変換結果を編集し，「変換結果から音声生成」でヨミLLMを再実行せずに合成できます．テストは管理者認証で実行し，APIキーや登録設定を変更しません．

Realtimeプロファイルで画像入力を有効にすると，公式形式の `conversation.item.create` / `input_image` によるJPEG・PNG入力が利用できます．詳細は[Realtime仕様](REALTIME.ja.md#画像入力vision)を参照してください．

Realtimeプロファイルで音声直接入力を有効にすると，録音済み音声を公式形式の `input_audio` で登録できます．STTを行わず音声対応LLMに転送します．テスト画面は画像とブラウザでデコード可能な音声ファイルに対応します．詳細は[Realtime仕様](REALTIME.ja.md#録音済み音声入力)を参照してください．

#### 絵文字・音声表現制御

TTSヨミプロファイルの「読み方補正」「許可リスト以外の絵文字を除去」「音声表現用の絵文字を自動付与」は個別に設定できます．既存プロファイルは読み方補正のみ有効で，新機能は既定OFFです．IrodoriTTS用の39種類の絵文字と意味を既定リストに用意し，サーバ側で固定の定義として使用します．自動付与はヨミLLMが読み方補正と同じ呼び出しで実施し，控えめ・標準・豊かを指定できます．ルール方式でも自動付与を有効にした場合はLLMの選択が必要です．除去だけならLLMは不要です．

除去はUnicode書記素単位で実施し，ZWJ連結，国旗，肌色修飾，キーキャップなどを途中で切断しません．絵文字とみなされる一部の記号も除去対象です．許可された絵文字は定義の表記に正規化されます．自動付与がONで除去がOFFの場合，LLMが新たに追加した許可外絵文字は除去しますが，元の許可外絵文字は除去対象にしません（LLMによる変換で失われる可能性はあります）．タイムアウトやエラー時は原文に除去設定のみ適用し，途中のLLM出力は使用しません．通常TTSとRealtime音声合成の両方に適用し，会話履歴や表示用原文は変更しません．除去後に空となった入力は通常TTSでは400を返し，Realtimeでは該当区間の音声合成を省略します．モデルごとの絵文字効果は異なり，実機での調整が必要です．API TestのTTSで確認できます．


### Realtimeの自発的応答と独立推論

`response.create` によるマイク入力なしの発話，応答ごとの指示・出力形式・ツール選択，`conversation: "none"` とマルチモーダル `input` による独立推論，応答IDを指定したキャンセル，assistant音声のtruncateに対応します．使用例，同時実行制限，再生制御とローカル処理方式の相違点は[Realtime API仕様](REALTIME.ja.md#自発的な応答会話履歴から独立した推論)を参照してください．


ユーザ発話がない応答では厳格なチャットテンプレートとの互換性のため，上流へのリクエストだけに補助userメッセージを追加します．上流LLMのHTTPエラー詳細とメッセージ構成をログに記録し，標準Realtimeイベントでもエラー詳細を通知します．ログの設定と注意点はRealtime API仕様を参照してください．
マイク音声認識は接続中の受理済みcommitに対し，空文字列・取消も含めて終了イベントを通知します．空認識では自動応答を生成しません．詳細は[音声認識の状態遷移](REALTIME.ja.md#音声認識の状態遷移)を参照してください．


#### Irodori-TTS v5のタグ制御

TTSヨミプロファイルの音声表現方式で，絵文字（v4/v4.1，既存設定の既定値），タグ（v5），なしを選択できます．自動付与は既存の `emoji_auto` 設定を共用します．タグ方式となしでは除去ON時にすべての絵文字を除去し，絵文字方式では許可リストを使います．v5では短い英語の自由記述タグと7種類の範囲タグを使用し，生成したタグの形式を検証します．失敗・タイムアウト時は原文に絵文字除去設定だけを適用します．タグは既存のヨミLLM呼び出しで付与し，表示用の原文は変更しません．TTSバックエンドに合う方式を手動で選択してください．[公式ガイド](https://github.com/Aratako/Irodori-TTS/blob/main/docs/inference.md)．Voice/Style Captionの制御やバックエンドの導入は今回の対象外です．

Irodori v4/v4.1では絵文字定義の既定値を「自動」とし，サーバ側の39種類の定義を除去処理とヨミLLMのプロンプトに自動適用します．手入力は不要です．独自定義の編集機能は廃止し，旧設定の独自定義は既定リストに置き換えます．自動付与と除去のON/OFF設定は従来どおり独立しています．

### STT言語設定とモデル再取得

Realtimeプロファイルの `stt_language` に ISO 639-1 の2文字コード（例：`ja`，`en`）を指定できます．空欄（既定）は上流STTの自動検出です．セッション単位では `session.update` の `session.audio.input.transcription.language` で上書きでき，空文字列または null で自動検出に戻します．通常のSTT API TestのTranscriptionにも言語指定欄があります．

モデル取得はバックエンド単位で処理します．失敗時は最後に取得したモデル情報を保持し，自動取得を30秒抑制します．手動再取得では直ちに再試行します．通常の推論APIは保存済みのモデル設定でルーティングし，モデル一覧APIまたは管理画面でモデル再取得を行います．正常な取得結果でモデルが消失した場合は従来どおり反映します．
