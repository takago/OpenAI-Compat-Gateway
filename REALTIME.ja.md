# Realtime・Voices 利用ガイド（v1.6.0-rc1）

[README](README.ja.md) | [English](REALTIME.md)

音声プロファイルとカスケード型の WebSocket Realtime エンジンを提供します．VAD・STT・LLM・TTSを独立したバックエンドと組み合わせて利用できます．OpenAI Realtime GA のイベント名に合わせていますが，完全互換ではありません．WebRTC は未実装です．

## 更新とセットアップ

既存の管理画面のバックアップ機能で SQLite を保存してから更新してください．`install.sh` は既存データベースを上書きせず，Realtime，MCP，Trafilaturaを含む全実行時Python依存パッケージを導入します．追加オプションは不要です．

```bash
sudo ./install.sh
```

Silero VAD の公式モデル（標準の 16/8 kHz 対応 `silero_vad.onnx`，state と sr を入力する版）を以下から取得します．ダウンロード後は運用者がファイルを検証し，所定の位置に配置してください．

```bash
curl -fL https://raw.githubusercontent.com/snakers4/silero-vad/master/src/silero_vad/data/silero_vad.onnx -o silero_vad.onnx
sudo install -m 0644 silero_vad.onnx /opt/openai-compat-gateway/silero_vad.onnx
sudo systemctl restart openai-compat-gateway
```

別の配置場所は systemd の `Environment=GATEWAY_VAD_MODEL=/path/to/silero_vad.onnx` で指定できます．ONNX モデルを含むファイルは同梱していません．VAD を無効にして手動 commit する場合は ONNX Runtime は不要です．既存の API 中継機能に追加の ML ライブラリは不要です．

## 管理画面

既存のバックエンドとモデルを登録・公開します．STT は `/v1/audio/transcriptions`，LLM は `/v1/chat/completions`，TTS は `/v1/audio/speech` を割り当てます．

### Voices

例：公開ID `sakura-calm`，TTSモデル `irodori-tts`，バックエンド音声ID `voice_001`，追加JSON：

```json
{"irodori":{"caption":"優しく穏やかな声で話す．"}}
```

統合キーによる `/v1/audio/speech` の `voice` として公開IDを使用できます．未登録の音声IDは従来どおりバックエンドに渡します．登録済みの公開音声IDを別のTTSモデルで使用するとエラーになります．追加JSONは既定値として扱い，同名のトップレベルのリクエスト項目があればリクエストを優先します．パススルーキーでは音声IDを変換しません．

### Realtime

公開ID（例：`realtime-fast`），公開STTモデル，公開LLMモデル，公開TTSモデル，既定音声を選択します．ASR専用プロファイルではLLMとTTSを両方空欄にします．TTSがPCMを返す際の実際のサンプリング周波数を設定してください（既定24 kHz．Irodoriなどで実際に48 kHz PCMが返る場合は48000を指定します）．出力は24 kHzのモノラル16-bit little-endian PCMに変換します．VADは32msフレームで処理します．

APIキーの「WS /v1/realtime」を有効にし，利用する公開RealtimeモデルIDを許可します．仮想モデルへのアクセス許可によって，管理者が構成したSTT・LLM・TTSをそのセッションから呼び出せます．個々のバックエンドへの直接アクセス権を追加する必要はありません．既存の全モデル・全エンドポイント許可キーは新しい仮想モデルにもアクセスできます．

`session.update` の `session.audio.input.transcription.model` で別の公開STTモデルIDを選択できます．初期値はプロファイルのSTTです．省略した更新では現在値を維持し，既定モデルに戻すにはプロファイルのSTT IDを明示します．別のSTTには同じAPIキーのモデル許可一覧（または `*`）にそのIDが必要です．Realtimeの内部呼出しなのでREST文字起こし権限は不要です．未公開・無効・非STT・未許可モデルは拒否し，セッション設定を変更しません．コミット済み音声のモデル・言語・promptはコミット時の設定を維持し，認識実行時にも別STTの権限を確認します．`transcription: null` はクライアント向け文字起こし通知を無効にしますが，内部STTは既定STTで処理します．ASR専用プロファイルではnullを拒否します．対応する項目は `model`，`language`，`prompt` です．`languages` や `keywords` など未対応項目は黙って無視せずエラーを返します．

## WebSocket 接続

`wss://<host>/v1/realtime?model=realtime-fast`，`Authorization: Bearer <統合キー>` を使用します．TLSリバースプロキシでWebSocket Upgradeが通るようにしてください．通常のHTTP用パススルーキーはこの新規WebSocket APIの対象外です．

```json
{"type":"session.update","session":{"type":"realtime","instructions":"日本語で話してください．","audio":{"output":{"voice":"sakura-calm"}}}}
```

入力：24 kHz / mono / PCM16をBase64にして `input_audio_buffer.append` で送信します．VADを無効にするには `session.audio.input.turn_detection` を `null` にし，`input_audio_buffer.commit` と `response.create` を送信します．応答は `response.output_audio.delta` の `delta` に同形式のBase64 PCMが含まれます．`response.output_audio_transcript.delta` には合成対象のテキストが含まれます．AECはクライアントまたはUSB音声デバイスが担当します．クライアントは割り込み時に自身の音声再生バッファを停止・破棄してください．

ASR専用は `?intent=transcription` で接続できます（許可済みASR専用プロファイルが1個の場合）．複数ある場合は `?intent=transcription&model=<ID>` と明示します．認識結果は `conversation.item.input_audio_transcription.completed` です．バックエンドの通常のファイル認識APIを発話区間ごとに呼び出す方式で，発話中の部分認識は未対応です．

## 音声認識の状態遷移

受理したマイク音声のcommitごとに，同一item_idの `input_audio_buffer.committed` と `conversation.item.added` を通知します．認識待ちの項目はLLM入力から除外し，認識終了時に `conversation.item.done` を通知し，クライアント向け文字起こしが有効なら次の終了イベントを1回通知します．

| 認識結果 | 終了イベント | 履歴・自動応答 |
|---|---|---|
| 有効な文字列 | `conversation.item.input_audio_transcription.completed` | 履歴に保持．VADのcreate_responseに従う |
| 空文字列・空白のみ（従来互換のnullも含む） | `conversation.item.input_audio_transcription.completed`（transcriptは空文字列） | 続けてconversation.item.deleted．自動応答なし．すでに発話開始で行った割り込みは取り消さない |
| STT失敗 | `conversation.item.input_audio_transcription.failed` | 項目を削除．自動応答なし |
| 認識待ち項目の削除 | `conversation.item.input_audio_transcription.failed`（code: transcription_cancelled） | 項目を削除．遅延認識結果は無視 |

クライアントはitem_idとcontent_indexで対応付けてください．`input_audio_buffer.clear` は未コミット音声のみを破棄し，`input_audio_buffer.cleared` を通知します．コミット済み認識は取り消しません．`response.cancel` は応答生成の中断であり，STTの中断ではありません．切断時は認識中・待機中の処理を終了しますが，切断済みクライアントへの終了通知はできません．受理できないcommitはerrorを返し，認識終了イベントは発行しません．`create_response=false` または手動commitの場合はクライアントから `response.create` を送信できます．通常会話の明示的応答は認識待ち処理の終了を待ちます．空認識後でも明示的な能動応答要求は有効です．

互換性上の制限：空認識・失敗時の自動削除，取消エラーコード，認識の直列処理，通常応答が認識終了を待つ動作はGateway独自の方針です．通常会話の `response.create` は応答タスク内で要求時点の未完了STTを待ちます．WebSocket受信ループはキャンセル，音声入力，項目削除を引き続き処理します．部分認識，ASRのlogprobs・usage，マイク音声項目の再取得，semantic VAD，ネイティブ音声モデルは未対応です．transcriptionをnullにしても内部マイクSTTは必要ですが，クライアントへの文字起こしイベントおよび会話項目内の認識文字列は通知しません（録音済み音声の直接入力は別機能）．応答usage・rate limit通知の生成は行いません．会話項目の通知はGAのadded/doneを使用し，旧createdイベントを重複発行しません．モデル生成項目はresponse.output_item.added/doneを通知しますが，公式APIが定義する通常会話向けの追加のconversation.item.added/done通知は未実装です．標準VADでは発話開始確定時に割り込みます．旧クライアントがspeech_start_msを明示した場合のみ文字起こし確定まで遅延します．idle_timeout_msは未実装です．公式APIへの完全準拠ではありません．

## 制約・検証範囲

- OpenAI Realtime GA の基本イベントのサブセットを実装．WebRTC・client_secrets・SIP・semantic VADは未実装．ツール呼び出しは基本対応．公式Python SDKによるテキスト対話，管理画面の音声対話，Open WebUIによる音声通話は利用者環境で確認済みです（全機能の結合試験は未実施）．
- STTは発話終了後の認識，TTSは文単位のHTTPレスポンスを受信してから音声チャンクを配信します．LLMストリーミングと文単位のTTSを非同期に重ねます．文末記号（`。．！？!?`）で区切り，読点・改行・固定文字数では分割しません．LLM生成終了時に残ったテキストも合成します．TTSバックエンドからの真の逐次PCM受信は未対応です．
- 応答中断はゲートウェイの処理タスクをキャンセルします．上流の推論停止はバックエンド次第です．truncateはassistant音声項目と送信済み音声長を検証し，項目IDを保持してLLMのコンテキストから発話テキストを除去します．再生済み音声の正確な復元・再取得は未対応です．
- 音声のサンプリング周波数・ONNXモデル・実機応答遅延・複数ユーザ同時負荷は運用環境で確認が必要です．公開運用前にアクセス制限と負荷・セキュリティの検証を行ってください．
- 模擬HTTPバックエンドを用いたWebSocket接続・ASR・LLMストリーム・TTS・音声ID変換・アクセス制御をテストしました．元のZIPの時点で失敗する2件（Irodori/Kokoroの旧統合キー独自APIテスト）は変更していません．

公式仕様： https://developers.openai.com/api/docs/guides/realtime

Silero VAD： https://github.com/snakers4/silero-vad

## ブラウザでのテスト対話

管理画面の API Test タブから Realtime を選びます（`/admin/realtime-test` で単独表示も可能）．登録済みのモデル・音声を選び「会話開始」を押してください．APIキーは不要です．HTTPS とマイク権限が必要です．Chrome / Edge を推奨します．マイク・スピーカーの選択はブラウザの対応状況に依存します．

AEC・ノイズ抑制・自動ゲインはブラウザ標準機能を使用し，既定で有効です．マイク入力は AudioWorklet で24 kHz PCM16に変換し，応答PCMはWeb Audioで再生します．発話による割り込み時は再生キューを破棄します．再生済み時間の推定値で標準の `conversation.item.truncate` を送ります．正確な音声デバイスの再生位置や単語単位の履歴復元は未対応です．AECの実際の効果はブラウザ・音響環境に依存します．

ブラウザの WebSocket API は Authorization ヘッダを設定できないため，管理画面専用の `/admin/realtime-test/ws` を使用します．管理者セッションとCSRFを検証し，通常の `/v1/realtime` と同じエンジンを使用します．公開APIでは引き続き統合キーが必要です．リバースプロキシでこのパスの WebSocket Upgrade も許可してください．公開APIの仕様は変更していません．

### Reasoning Effort

Realtimeモデルの編集画面で `auto`，`none`，`low`，`medium`，`high` を選択できます．`auto`（既定値）では `reasoning_effort` 自体を送信せず，バックエンドの既定動作に任せます．それ以外はLLMへの `/v1/chat/completions` に `reasoning_effort` を渡します．音声対話にはまず `none` を推奨します．対応値と実際の思考停止の可否はバックエンド・モデルに依存します．旧版の未指定および廃止した `minimal`，`xhigh`，`max` は `auto` として扱います．設定変更後は新しいセッションを開始してください．


## Function Calling

`session.update` または `response.create` の `tools` と `tool_choice` を Chat Completions に変換します．関数引数の delta/done と function_call 出力項目を配信し，`conversation.item.create` の `function_call_output` を受け付けます．関数はクライアント側で実行し，結果送信後に `response.create` を送ります．LLM側のツール呼び出し対応が必要です．Open WebUIからの音声通話は利用者環境で確認済みです．個別ツールの実行や全イベントの互換性までは確認していません．WebRTC，任意のresponse.input，正確な再生位置による履歴切り詰めは対象外です．


## MCPサーバ連携（初期実装）

RealtimeプロファイルにMCPサーバを割り当てると，会話用LLMが外部ツールを選択し，Gatewayが実行して結果をLLMに渡します．通常の `function` ツールは従来どおりクライアント側で実行します．内蔵ツールも外部MCPも未割当のプロファイルは従来の経路を利用します．通常のHTTP APIは変更しません．

### 管理画面での設定

1. Toolsタブの External MCP Servers で「＋ 追加」を選び，一意なIDとStreamable HTTPのMCPエンドポイントのURLを登録します（例：`http://192.168.1.20:8080/mcp`）．初期状態では無効かつ許可ツールなしです．
2. 認証方式は「認証なし」または「APIキー」を選択します．APIキーを直接入力してください．既定はヘッダー `Authorization`，プレフィックス `Bearer` です．`X-API-Key` 方式の場合はヘッダー名を変更し，プレフィックスを空欄にします．キーは平文でSQLiteに保存し，管理APIには返しません．編集時は空欄で既存キーを維持できます（URL変更時は再入力が必要）．認証なしに変更すると保存済みキーを削除します．変更は再起動なしで次回のツール取得・実行に反映し，キャッシュも次回取得時に更新します．実行中の通信は取り消しません．認証付き接続にはHTTPSを推奨します．環境変数による認証は廃止しました．既存の認証なしサーバはそのまま利用できます．
3. 登録後にToolsを選ぶと，MCPの `tools/list` でツール定義を取得します．実行を許可するツールにチェックを付けて保存します．信頼できるサーバについては，編集画面で全ツールの自動実行を許可することもできます．
4. MCPサーバを有効にし，Realtimeタブで対象プロファイルを編集して利用するMCPサーバを選択します．内蔵ツールも外部MCPも未割当のプロファイルには影響しません．
5. テスト対話で外部ツールを必要とする指示を入力します．ログにMCPのツール名，引数，結果が表示されます．認証情報や機密データが含まれるツールを試す際にはログの取り扱いに注意してください．

FusionVRMなどの接続先の実際のMCP URLを使用してください．GatewayにはFusionVRM固有のツール名や処理はありません．LLMはFunction Calling対応モデルを指定し，vLLM等では適切なtool parserを有効にしてください．

### Realtime APIからの明示指定

プロファイルに設定されたMCPサーバは，クライアントの変更なしで利用されます．`session.update` / `response.create` の `tools` にMCP定義を指定すれば，利用サーバを登録済みのものに限定できます．例えば：

```json
{
  "type": "session.update",
  "session": {
    "tools": [
      {"type": "mcp", "server_label": "fusionvrm", "require_approval": "never"}
    ],
    "tool_choice": "auto"
  }
}
```

`server_label` は登録IDです．`server_url` を指定する場合は登録URLと完全に一致させる必要があります．`allowed_tools`（名前の配列）は管理者の許可範囲をさらに狭めるために指定できます．クライアントによる接続先や認証情報の上書きは拒否します．MCP指定を含まない場合はプロファイルの有効なサーバを使用します．`tool_choice: "none"` で当該応答のツールを無効にできます．

GatewayはMCPのツール名をサーバID付きのFunction Calling用名に変換し，`mcp_call` 項目および `response.mcp_call_arguments.*`，`response.mcp_call.*`，`mcp_list_tools.*` の基本イベントを返します．MCPのみの呼び出しでは同じRealtime応答内で再推論し，音声を継続します．クライアント実行型のfunctionも含む場合は，その `function_call_output` をすべて送信した後にクライアントから `response.create` を送ってください．

### 制限と安全性

- 対応通信方式はStreamable HTTPのみです．MCP SDK v1を使用します．SSE専用の旧方式，stdio，OAuth，承認要求・承認応答イベントは未対応です．実行許可は管理者による事前承認です．
- 1応答につき最大8回のMCP実行ラウンド，最大16呼び出し（MCPを含むラウンドの合計），逐次実行です．結果は最大64 KiBで，画像・音声などのバイナリはLLMに渡しません．同一応答中の同一失敗呼び出しは再実行しません．
- MCPツール一覧の探索はサーバ単位で並列に行います．Realtimeの探索期限は登録タイムアウトと3秒の小さい方です．成功した一覧はRealtimeセッション内で30秒キャッシュします．接続・探索・実行通信の例外が発生したサーバは30秒間一時除外し，キャッシュを破棄します．期限後の次の応答で再探索します（バックグラウンド再接続は行いません）．設定変更時は別の設定として扱います．
- `tool_choice: "auto"` の通常対話では，停止したMCPサーバを除外し，正常なMCP・内蔵ツール・クライアント実行型functionおよび音声・テキスト生成を継続します．利用不能なサーバはLLMにも通知し，必要な場合に制約を説明するよう指示します．`mcp_list_tools.failed` にGateway独自の `server_label` を付け，障害サーバを識別できます．ログにはサーバID・障害段階・例外型を記録し，認証情報や例外の生メッセージは記録しません．特定MCPの強制選択や `required` で利用可能なツールがない場合は，要求を勝手に変更せず明示的な応答エラーを返します．
- 一覧取得・各ツール実行ごとにSDKセッションを作成するため，MCPセッション固有の状態を複数操作間で維持するサーバは未対応です．サーバアプリケーション側で保持する状態とは別です．実際のツール実行には引き続き登録タイムアウトが適用されます．
- キャンセル時は待機・通信を中止しますが，外部システムですでに実行された副作用を取り消すことはできません．
- MCPツールの実行直前にAPIキー，プロファイル，サーバ設定，ツール許可，JSON Schemaを確認します．接続先は管理者が登録する信頼できるサーバに限定し，ツールの説明や出力に含まれる外部命令を信頼しない運用を行ってください．
- OpenAIのRealtime MCP仕様の一部に対応した初期実装で，全イベント・全SDK・Open WebUIのMCPイベント互換性を保証するものではありません．

## チャットテンプレート互換性とログ

RealtimeからLLMへ送信する際，セッションのinstructionsと会話履歴のsystemメッセージを出現順に結合し，単一の先頭systemメッセージに正規化します．user・assistant・toolの相対順序とセッション内の元の履歴は変更しません．途中で追加されたsystem指示の位置はLLMへの送信時に失われます．通常のChat Completionsの中継処理には適用しません．

userメッセージが存在しないRealtime応答では，上流Chat Completionsへのリクエストにのみ空でない補助userメッセージを追加します．先頭のsystem指示と既存のassistant・toolの順序を維持し，厳格なチャットテンプレートでの `No user query found in messages.` 等のエラーを回避します．補助メッセージは会話履歴や会話項目イベントに追加しません．userメッセージがある通常のリクエストは変更しません．`tool_choice: "none"` の場合は上流へのtoolsとtool_choiceを省略し，サーバ側ツールも実行しません．

上流STT・LLM・TTSのHTTPエラーは処理名とステータスをログ出力します．LLMのエラー本文は既定で出力し（最大4096バイトを読み込み，最大2000文字を表示），応答IDとmessagesの構成（role，文字数，コンテンツの種類，ツール設定）も記録します．プロンプト本文は構成ログに出力しません．DEBUGレベルでは成功時も構成を確認できます．`REALTIME_LOG_UPSTREAM_ERRORS=0` でエラー本文のログを無効化し，`=1` でSTT・TTSも有効化できます．一般的な認証情報やメディアデータは可能な範囲で伏せますが，上流エラーに会話内容等が含まれる可能性があるため，ログの管理に注意してください．LLMのHTTPエラー詳細は標準の `error` イベントと `response.done.response.status_details.error.message` にも返します．本文ログを無効化してもクライアントへのエラー詳細は返します．独自イベントは追加しません．


## Apache経由の接続

通常のHTTP APIが動作するにもかかわらずRealtimeだけが接続できない場合は，WebSocket Upgradeの転送を確認してください．Apache 2.4.47以降で，別のHTTPSリバースプロキシ（例：18765番ポート）を経由する構成では，既存のVirtualHost内の設定を次のように変更できます．

```apache
SSLProxyEngine On
ProxyPreserveHost On
ProxyPass        /v1/ https://127.0.0.1:18765/v1/ upgrade=websocket
ProxyPassReverse /v1/ https://127.0.0.1:18765/v1/
```

```bash
sudo apache2ctl configtest
sudo systemctl reload apache2
```

18765番は構成例です．既存の転送先とTLS検証設定を維持してください．管理画面も同じプロキシで公開する場合は `/admin/realtime-test/ws` のUpgradeも許可します．この変更によって443番ポート経由で通常のHTTP APIとRealtimeを共通のベースURLで利用できることを確認しました．

## Open WebUIから利用する

Open WebUIの音声設定で通話モードをリアルタイム，プロバイダーをOpenAI / OpenAI互換とします（表示名はバージョンに依存します）．

| 項目 | 設定例 |
|---|---|
| APIベースURL | `https://ai.example.com/v1` |
| APIキー | Realtimeを許可した統合キー |
| 音声モデル | `realtime-fast`（公開RealtimeモデルID） |
| ボイス | `sakura-calm`（公開音声ID） |
| 入力音声の文字起こしモデル | Realtime既定STTまたは利用を許可された公開STTモデルID |

音声モデル欄にはTTSモデルIDではなくRealtimeモデルIDを指定します．内部LLMがFunction Callingに対応している必要があります．vLLMでは使用モデルに対応するツールパーサーと自動ツール選択の設定を確認してください．

## 公式Python SDKからテキスト対話

```bash
pip install -U 'openai[realtime]'
export GATEWAY_API_KEY='your-key'
```

```python
import asyncio
import os
from openai import AsyncOpenAI

client = AsyncOpenAI(
    base_url="https://ai.example.com/v1",
    api_key=os.environ["GATEWAY_API_KEY"],
)

async def main():
    async with client.realtime.connect(model="realtime-fast") as conn:
        await conn.session.update(session={
            "type": "realtime",
            "output_modalities": ["text"],
            "instructions": "日本語で簡潔に回答してください．",
        })
        while True:
            text = await asyncio.to_thread(input, "User > ")
            if text.strip() == "/exit":
                break
            if not text.strip():
                continue
            await conn.conversation.item.create(item={
                "type": "message", "role": "user",
                "content": [{"type": "input_text", "text": text}],
            })
            await conn.response.create()
            print("AI > ", end="", flush=True)
            async for event in conn:
                if event.type == "response.output_text.delta":
                    print(event.delta, end="", flush=True)
                elif event.type == "response.done":
                    print()
                    break
                elif event.type == "error":
                    print(event)
                    return

asyncio.run(main())
```

URL・モデルIDは実環境に合わせて変更します．会話履歴は接続中のセッションに保持され，切断後に自動復元されるわけではありません．

## トラブルシューティング

```bash
sudo journalctl -u openai-compat-gateway -f
```

| 症状 | 確認事項 |
|---|---|
| WebSocket HTTP 403 | 統合キー，Realtime権限，公開モデルID |
| HTTP APIは動くがRealtimeが接続できない | リバースプロキシのUpgrade設定 |
| Provider rejected voice configuration | Realtimeモデル・音声・セッション設定・対応イベント |
| Voice provider rejected a request | 上流STT・LLM・TTSのHTTPエラーとログ |
| System message must be at the beginning | Realtimeのsystem正規化が入った版を使用しているか |
| 声の高さや速度がおかしい | TTS PCMサンプルレートが実出力と一致するか |
| AI自身の音声で割り込む | ブラウザAEC，ヘッドホン，またはAEC付き音声デバイス |
| 応答が遅い | Reasoning Effort，VAD無音時間，バックエンドの応答速度 |

### 連続発話の診断

Open WebUI等で通話が終了する場合は，systemdサービスのオーバーライドに `Environment="REALTIME_DEBUG=1"` を設定して再起動し，`journalctl -u openai-compat-gateway -f` を確認してください．イベント種別，関連ID，応答状態を記録します．音声チャンクや会話本文は記録しません．診断後は設定を解除してください．

### 発話開始判定と割り込み

`speech_start_ms`（Realtimeプロファイルの内部設定，32〜1000ms，既定160ms）で連続音声判定時間を指定できます．32ms単位で切り上げ，`prefix_padding_ms`（プロファイルでは `prefix_ms`）に判定時間を加えた音声を保持します．通常の `session.created` / `session.updated` では独自項目を返しません．標準の `interrupt_response: true` では，発話開始を確定した時点で `input_audio_buffer.speech_started` を送り，STTを待たずに既定の応答をキャンセルします．独立応答には影響しません．WebSocketクライアントは再生を止め，未再生音声を破棄し，再生済み時間で `conversation.item.truncate` を送信します．空の認識結果は破棄しますが，すでに行った割り込みは取り消しません．新しい割り込み発話が確定した場合，古い音声の文字起こしは完了して履歴に残りますが，自動応答は抑止します．割り込みOFFでは既存の生成完了を待つ従来のローカル動作を維持します．

移行期間中は，`session.audio.input.turn_detection` に独自項目 `speech_start_ms` を明示する旧クライアントについては，指定された開始時間と文字起こし確定時の割り込みを維持します．新クライアントはこの項目を送らず，接続し直して標準のセッション設定を使用してください．旧動作は新クライアントには不要です．`REALTIME_DEBUG=1` でサーバの判定ログを，テスト画面のデバッグチェックでブラウザコンソールの再生停止理由を確認できます．

## 内蔵ツール

Toolsタブの Built-in Tools で設定・有効化し，Realtimeプロファイルの Built-in Tools で選択します．SearXNGのURLは `/search` を除いたベースURLを指定し，保存後に単体テストを行ってください．

Realtimeプロファイルの `builtin_tools` 配列で選択し，管理者による個別の有効設定も必要です．管理API `POST /admin/api/builtin-tools/{name}` は設定保存，`POST /admin/api/builtin-tools/{name}/test` は保存済み設定での単体試験（JSON引数）です．両者とも管理者認証とCSRFが必要です．内蔵ツールは `builtin__` 名前空間でLLMに提示され，外部イベントはGateway独自拡張として `server_label: builtin` の `mcp_call` を再利用します．クライアントが結果を送る必要はありません．内蔵と外部MCPは同一の8ラウンド・16呼び出し制限を共有し，内蔵ツールを選択したプロファイルではツール実行時間の合計を120秒に制限します（LLM，TTS，ツール一覧取得は別）．外部サイトのデータは信頼できない入力です．プロンプトインジェクションを完全に防ぐものではありません．

### HTTPSと独自CA証明書

標準のsystemdサービスは `SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt` を設定します．研究室内の独自CAはOSの信頼ストアに登録してください．Web検索とWeb本文取得はPythonの標準SSLコンテキストを明示的に使用し，環境変数によるHTTPプロキシは使用しません．証明書検証とホスト名検証は有効のままです．

### ツール実行時の応答速度

サーバ側ツールはLLMの引数生成が完了した時点で実行を開始し，先行する発話のTTS処理と並行します．次の推論ラウンドはツール実行と先行音声の送信が完了してから開始するため，音声の順序を維持します．外部MCPのツール定義はRealtimeセッション内で30秒間キャッシュします．登録設定や認証情報の変更時には再取得し，実行時の権限確認は従来どおり行います．管理画面のツール一覧取得はキャッシュを使用しません．外部MCPの接続自体は従来どおり呼び出しごとに確立し，ツールは逐次実行します．

### ツール引数のストリーミング

通常のFunction Calling，外部MCP，内蔵ツールで共通の引数イベント管理を使用します．`response.output_item.added` の引数は空文字列とし，登録済みツール名が一意に確定した後は，上流の引数断片を `response.function_call_arguments.delta` または `response.mcp_call_arguments.delta` で逐次送信します．確定前の断片も順序を維持して転送します．別の登録名の接頭辞と一致する場合は，生成終了まで確定を待つことがあります．出力インデックスは項目の通知時に割り当て，項目IDとクライアント実行型の呼び出しIDは維持します．deltaの連結結果は `.done` の引数と一致します．クライアントは `.done` の引数を追加せず確定値として扱い，実行前に項目・応答の状態を確認してください．中断時は通知済み項目をincompleteとして終了し，名前未確定の項目は実行可能な項目として通知しません．サーバ側ツールは生成完了後，既存の引数・権限検証を経て実行します．ツールの実行結果は従来どおり一括送信します．TTSとの並行化とツール一覧のキャッシュは維持します．テスト画面では引数の逐次表示と不一致の検出を行います．

### ヨミフィルタ

接続時の標準APIキー設定に従って，音声合成用の文だけを変換します．変換と音声合成は順序を保った別タスクで処理し，割り込み時は両方をキャンセルします．表示テキスト，音声トランスクリプト，会話履歴，ツール引数は原文のままです．設定変更は再接続時に反映されます．詳細はREADME.ja.mdを参照してください．

## 画像入力（Vision）

Realtimeプロファイルの画像入力を有効にし，画像対応のChat Completions LLMを指定します．既存プロファイルでは既定で無効です．クライアントはOpenAI公式形式で画像を登録します．

```json
{"type":"conversation.item.create","item":{"id":"image_1","type":"message","role":"user","content":[{"type":"input_image","image_url":"data:image/jpeg;base64,...","detail":"auto"}]}}
```

`...` は実際のBase64画像データに置き換えてください．JPEG・PNGに対応します．登録時は `conversation.item.added` と `conversation.item.done` が返り，LLMは呼び出しません．登録完了後に音声で質問するか，テキストを登録して `response.create` を送信してください．画像とテキストの混在，複数画像，ツール実行後の再推論に対応します．連続するユーザ項目に画像がある場合のみ，上流への送信時に一つのマルチモーダルメッセージへ結合します．項目IDは個別に保持します．画像は `conversation.item.delete` またはセッション終了まで保持されます．推論開始後に到着した画像がその推論に反映される保証はありません．

Gateway独自の既定上限は，デコード後の画像1枚5MiB，32枚，総容量32MiBです（設定可能な最大値はそれぞれ10MiB，64枚，64MiB）．WebSocketやプロキシのメッセージサイズ制限も適用されます．画像URLの外部取得，自動縮小，自動削除，ディスクへの永続化は行いません．Base64と画像シグネチャを検証し，完全な画像デコードは上流側に委ねます．通常のデバッグログに画像本体を出力しません（上流エラー本文の明示的なログ有効化時は，上流が反映したデータに注意してください）．画像とツールを併用する場合はLLMと推論サーバ双方の対応が必要です．API TestのRealtime画面では画像登録・削除・テキスト質問を試せます．画像登録中はマイク送信を一時停止するので，登録完了後に発話してください．

公式仕様の部分対応です．assistant音声履歴，conversation.item.createによる直接のfunction_call登録は未対応です．response.create.inputによる個別コンテキストには対応しています．マイク音声は従来の `input_audio_buffer.append` と `input_audio_buffer.commit` またはServer VADを利用してください．未対応項目のエラーを具体化しました．`previous_item_id` によるメッセージ挿入に対応しますが，ツール呼び出しと結果の間への挿入は避けてください．視覚連動VADで画像登録順序を確実にするには，必要に応じて自動応答を無効にし，画像の登録確認と音声コミット後に `response.create` を送信してください．

公式仕様：https://developers.openai.com/api/reference/resources/realtime/client-events

## 録音済み音声入力

Realtimeプロファイルの `audio_enabled`（既定はfalse）を有効にし，音声対応LLMを選択します．`conversation.item.create` のユーザメッセージの `input_audio.audio` に24kHz・モノラル・符号付きPCM16リトルエンディアンの生データをBase64化して格納します．WAVヘッダは含めません．Gatewayは検証後，音声を情報損失なくPCM WAVに格納し，Chat Completionsの `input_audio` 形式で会話履歴に保持します．登録時は `conversation.item.added` と `conversation.item.done` のみ通知し，STT・LLM推論・再生割り込みは行いません．文字起こし完了イベントも通知しません．登録完了後に質問や `response.create` を送信してください．接続先はWAVの `input_audio` とストリーミング，必要に応じてツール併用に対応する必要があります．非対応時に自動的に文字起こしへ切り替えることはありません．画像・テキストとの混在が可能です．削除は `conversation.item.delete` を使用します．

音声1部分は100ms以上，1会話項目あたり合計120秒以下，セッションあたり生PCM合計32MiB以下です（Gateway独自制限）．音声はセッションメモリに保持し，永続保存しません．テスト画面ではブラウザでデコード可能な音声を24kHzモノラルPCM16に変換します．元ファイルの上限は32MiBです．選択可能なファイル形式はプロファイルの許可設定に従います．マイク入力は従来どおりSTTを経由し，TTS・ヨミフィルタ・ツールのストリーミング処理は変更しません．音声の再生・再取得および公式Realtimeモデルの完全な音声直接処理には未対応です．

## 自発的な応答・会話履歴から独立した推論

マイク入力なしで公式の `response.create` を使用できます．[公式クライアントイベント](https://developers.openai.com/api/reference/resources/realtime/client-events)，[公式サーバイベント](https://developers.openai.com/api/reference/resources/realtime/server-events)を参照してください．

```json
{"type":"response.create","response":{"instructions":"タイマーの終了をユーザに知らせてください．","output_modalities":["audio"],"tool_choice":"none"}}
```

既定の `conversation: "auto"` は通常の会話履歴を使用し，応答を追加します．`instructions`，`output_modalities`，`tools`，`tool_choice`，`max_output_tokens` は応答単位で設定でき，セッションの既定値は変化しません．`tool_choice` は `auto`，`none`，`required`，特定のクライアント関数，登録済みMCPサーバ・ツールの指定（`{"type":"mcp","server_label":"demo","name":"echo"}`）に対応します．明示的な `tools: []` はその応答でプロファイル由来のツールを含めて無効化します．サーバ側ツールの管理者による実行許可は従来どおりです．systemメッセージだけの入力を拒否するバックエンドでは，`input` にuserメッセージを指定してください．

```json
{"type":"response.create","response":{"conversation":"none","output_modalities":["text"],"instructions":"画像を分析してください．","tool_choice":"none","metadata":{"purpose":"vision"},"input":[{"type":"item_reference","id":"existing_image_item"},{"type":"message","role":"user","content":[{"type":"input_text","text":"何か異常はありますか？"}]}]}}
```

`input` は応答の入力コンテキストを置き換えます．`[]` は空のコンテキスト，省略時は通常の会話コンテキストを使用します．テキスト・画像・直接入力音声（従来のプロファイルの許可・容量制限に従う），通常会話の項目参照，明示的な関数呼び出しと結果を指定できます．developerメッセージは互換性のためsystemに変換します．`input` 自体は通常の会話に追加しません．`conversation: "none"` では応答とサーバ側ツール結果も通常会話に追加しません．独立推論のクライアント関数を継続するときは，元の必要なコンテキスト，関数呼び出し項目と `function_call_output` を次の `response.input` に明示してください．通常会話への関数結果登録は行わないでください．独立推論の同時実行数は1セッション4件，inputの項目数は100件を上限とします（Gateway独自制限）．自発的な発話のトリガーはクライアントが送信します．

`response.created` と `response.done` の `response.id`，および各deltaの `response_id` を使用して応答を区別してください．`metadata` は応答に引き継がれ，独立推論の `conversation_id` はnullです．通常会話の応答中に別の明示的な通常応答を要求した場合はエラーとなります．標準VADでは発話開始確定時に通常応答を中断し，独立推論は中断しません．自動応答が有効なとき，同じ発話に対して明示的な `response.create` を重複して送信しないでください．自動応答を無効にした場合は音声コミット後に要求できます．STTが未完了でも `response.created` を返し，応答タスクだけが要求時点でコミット済みの音声の文字起こしを待ちます．WebSocketは `response.cancel`，音声追加・クリア・コミット，項目削除，セッション更新等を引き続き受信できます．応答のキャンセル（標準VADによる割り込みを含む）は `response.done` の `cancelled` として通知し，文字起こし自体はキャンセルしません．独立推論はこの待機の影響を受けません．受理した明示応答は待機対象音声の自動応答に優先し，後から明示応答をキャンセルしてもその自動応答は再開しません．要求後にコミットした音声は待機対象に加えません．STT失敗・項目削除・空の認識結果ではその項目を破棄し，残りの会話履歴を使用する従来の方針を維持します．STTジョブの順序制御と上流タイムアウトは変更しません．

```json
{"type":"response.cancel","response_id":"resp_to_cancel"}
```

ID省略時は通常応答をキャンセルします．存在しない／終了した応答のキャンセルは接続を維持してエラーを返します．中断後は `response.done` の `status: "cancelled"` を確認し，新たな応答を要求できます．Gateway側のLLM・ヨミ・TTSタスクは終了処理まで待ちますが，バックエンド側の推論や外部ツールの副作用を必ず停止できるわけではありません．クライアント側の再生キューはクライアントで破棄し，各応答IDで音声を区別してください．

```json
{"type":"conversation.item.truncate","item_id":"assistant_audio_item","content_index":0,"audio_end_ms":500}
```

実際の再生済み時間をクライアントから指定します．未知の項目，音声以外の項目，0以外のcontent_index，送信済み時間を超える指定は拒否します．対象の通常応答が生成中ならキャンセルし，項目IDと切り詰めた音声長を保持して，ツール呼び出しに付随する文章も含めて発話テキストを以後のLLMコンテキストから除去します．単語単位の時刻情報やassistantのPCMそのものを保存していないため，再生済み音声の正確な復元・再取得やネイティブ音声コンテキストの完全再現はできません．独立推論の出力は通常会話項目ではないため，通常会話のtruncate対象外です．

既存のマイクSTT，TTSヨミ，文単位の音声合成，Function Calling・MCPの経路は維持します．同じバックエンドで独立推論を並行実行すると計算資源の競合が起こり得ます．使用量の統計は生成しません．公式Realtime APIの部分対応であり，ネイティブ音声モデルと完全に同じ動作を保証するものではありません．

### MCP認証情報のバックアップ

MCP APIキーはSQLiteに平文で保存され，DBバックアップにも含まれます．DBとバックアップは認証情報として厳重に保管してください．標準サービスは専用ユーザ，DB権限0600，格納ディレクトリ権限0700，UMask=0077を使用します．別途鍵ファイルを管理する必要はありません．復元には既存のSQLite復元機能を使用できます．

### TTSヨミの絵文字制御

APIキーに割り当てたTTSヨミプロファイルで絵文字の除去・自動付与を有効にできます．文単位の音声合成入力にのみ適用し，応答イベントの原文と会話履歴は維持します．タイムアウト時は原文に除去設定のみを適用します．除去後の空区間は音声合成を省略します．独自イベントは追加していません．


### Irodori-TTS v5の音声表現方式

TTSヨミの `expression_format` は `tags`（v5），`emoji`（従来方式），`none`（なし）を選択できます．タグは既存の音声合成区間内に付与し，範囲タグは区間内で閉じます．Realtimeイベントの追加やLLM呼び出し回数の増加はありません．

v4/v4.1の音声表現では `emoji_source: "irodori"` により39種類の既定定義を自動使用します．旧設定の独自定義は既定リストに置き換えられ，Realtimeイベントの変更は不要です．

### STT言語設定とモデル再取得

Realtimeプロファイルの `stt_language` に ISO 639-1 の2文字コード（例：`ja`，`en`）を指定できます．空欄（既定）は上流STTの自動検出です．セッション単位では `session.update` の `session.audio.input.transcription.language` で上書きでき，空文字列または null で自動検出に戻します．通常のSTT API TestのTranscriptionにも言語指定欄があります．

モデル取得はバックエンド単位で処理します．失敗時は最後に取得したモデル情報を保持し，自動取得を30秒抑制します．手動再取得では直ちに再試行します．通常の推論APIは保存済みのモデル設定でルーティングし，モデル一覧APIまたは管理画面でモデル再取得を行います．正常な取得結果でモデルが消失した場合は従来どおり反映します．

内蔵テスト画面も標準の発話開始イベントで再生を停止し，Web Audioの再生時刻を用いた推定再生済み時間で履歴を切り詰めます．発話開始判定時間はプロファイルの表示専用項目です．
