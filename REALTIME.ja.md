# Realtime・Voices 開発版（1.3.0-dev）

既存の v1.2 系ソースに音声プロファイルとカスケード型の WebSocket Realtime エンジンを追加した開発版です．OpenAI Realtime GA のイベント名に合わせていますが，完全互換ではありません．WebRTC は未実装です．

## 更新とセットアップ

既存の管理画面のバックアップ機能で SQLite を保存してから更新してください．`install.sh` は既存データベースを上書きしません．

```bash
sudo ./install.sh
sudo /opt/openai-compat-gateway/.venv/bin/pip install -r /opt/openai-compat-gateway/requirements-realtime.txt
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

公開ID（例：`realtime-fast`），公開STTモデル，公開LLMモデル，公開TTSモデル，既定音声を選択します．ASR専用プロファイルではLLMとTTSを両方空欄にします．TTSがPCMを返す際の実際のサンプリング周波数を設定してください（既定24 kHz）．出力は24 kHzのモノラル16-bit little-endian PCMに変換します．VADは32msフレームで処理します．

APIキーの「WS /v1/realtime」を有効にし，利用する公開RealtimeモデルIDを許可します．仮想モデルへのアクセス許可によって，管理者が構成したSTT・LLM・TTSをそのセッションから呼び出せます．個々のバックエンドへの直接アクセス権を追加する必要はありません．既存の全モデル・全エンドポイント許可キーは新しい仮想モデルにもアクセスできます．

## WebSocket 接続

`wss://<host>/v1/realtime?model=realtime-fast`，`Authorization: Bearer <統合キー>` を使用します．TLSリバースプロキシでWebSocket Upgradeが通るようにしてください．通常のHTTP用パススルーキーはこの新規WebSocket APIの対象外です．

```json
{"type":"session.update","session":{"type":"realtime","instructions":"日本語で話してください．","audio":{"output":{"voice":"sakura-calm"}}}}
```

入力：24 kHz / mono / PCM16をBase64にして `input_audio_buffer.append` で送信します．VADを無効にするには `session.audio.input.turn_detection` を `null` にし，`input_audio_buffer.commit` と `response.create` を送信します．応答は `response.output_audio.delta` の `delta` に同形式のBase64 PCMが含まれます．`response.output_audio_transcript.delta` には合成対象のテキストが含まれます．AECはクライアントまたはUSB音声デバイスが担当します．クライアントは割り込み時に自身の音声再生バッファを停止・破棄してください．

ASR専用は `?intent=transcription` で接続できます（許可済みASR専用プロファイルが1個の場合）．複数ある場合は `?intent=transcription&model=<ID>` と明示します．認識結果は `conversation.item.input_audio_transcription.completed` です．バックエンドの通常のファイル認識APIを発話区間ごとに呼び出す方式で，発話中の部分認識は未対応です．

## 制約・検証範囲

- OpenAI Realtime GA の基本イベントのサブセットを実装．WebRTC・client_secrets・SIP・semantic VADは未実装．ツール呼び出しはdev5以降で基本対応．公式SDKによるテキスト対話は利用者環境で確認済み（全機能の結合試験は未実施）．
- STTは発話終了後の認識，TTSは文単位のHTTPレスポンスを受信してから音声チャンクを配信します．LLMストリーミングと文単位のTTSを非同期に重ねます．TTSバックエンドからの真の逐次PCM受信は未対応です．
- 応答中断はゲートウェイの処理タスクをキャンセルします．上流の推論停止はバックエンド次第です．音声の正確な再生済み部分の履歴復元は未対応で，truncateは対象の会話項目を取り除きます．
- 音声のサンプリング周波数・ONNXモデル・実機応答遅延・複数ユーザ同時負荷は運用環境で確認が必要です．本開発版をそのままインターネットに公開することは推奨しません．
- 模擬HTTPバックエンドを用いたWebSocket接続・ASR・LLMストリーム・TTS・音声ID変換・アクセス制御をテストしました．元のZIPの時点で失敗する2件（Irodori/Kokoroの旧統合キー独自APIテスト）は変更していません．

公式仕様： https://developers.openai.com/api/docs/guides/realtime

Silero VAD： https://github.com/snakers4/silero-vad

## ブラウザでのテスト対話

管理画面の Realtime タブにある「テスト対話」を押します（`/admin/realtime-test`）．登録済みのモデル・音声を選び，Realtime の利用を許可された統合キーを入力して「会話開始」を押してください．HTTPS とマイク権限が必要です．Chrome / Edge を推奨します．マイク・スピーカーの選択はブラウザの対応状況に依存します．

AEC・ノイズ抑制・自動ゲインはブラウザ標準機能を使用し，既定で有効です．マイク入力は AudioWorklet で24 kHz PCM16に変換し，応答PCMはWeb Audioで再生します．発話による割り込み時は再生キューを破棄します．再生位置に応じた正確な履歴復元は未対応です．AECの実際の効果はブラウザ・音響環境に依存します．

ブラウザの WebSocket API は Authorization ヘッダを設定できないため，管理画面専用の `/admin/realtime-test/ws` を使用します．管理者セッション・CSRF・統合キーの全てを検証し，通常の `/v1/realtime` と同じエンジン・権限チェックを使用します．キーはURLやブラウザストレージに保存しません．リバースプロキシでこのパスの WebSocket Upgrade も許可してください．公開APIの仕様は変更していません．

### Reasoning Effort

Realtimeモデルの編集画面で `auto`，`none`，`low`，`medium`，`high` を選択できます．`auto`（既定値）では `reasoning_effort` 自体を送信せず，バックエンドの既定動作に任せます．それ以外はLLMへの `/v1/chat/completions` に `reasoning_effort` を渡します．音声対話にはまず `none` を推奨します．対応値と実際の思考停止の可否はバックエンド・モデルに依存します．旧版の未指定および廃止した `minimal`，`xhigh`，`max` は `auto` として扱います．設定変更後は新しいセッションを開始してください．


## dev5：Function Calling（開発版）

`session.update` または `response.create` の `tools` と `tool_choice` を Chat Completions に変換します．関数引数の delta/done と function_call 出力項目を配信し，`conversation.item.create` の `function_call_output` を受け付けます．関数はクライアント側で実行し，結果送信後に `response.create` を送ります．LLM側のツール呼び出し対応が必要です．Open WebUI実機との互換性は未検証です．WebRTC，MCP，任意のresponse.input，正確な再生位置による履歴切り詰めは対象外です．


## dev6：チャットテンプレート互換性

RealtimeからLLMへ送信する際，セッションのinstructionsと会話履歴のsystemメッセージを出現順に結合し，単一の先頭systemメッセージに正規化します．user・assistant・toolの相対順序とセッション内の元の履歴は変更しません．途中で追加されたsystem指示の位置はLLMへの送信時に失われます．通常のChat Completionsの中継処理には適用しません．

上流STT・LLM・TTSのHTTPエラーは処理名とステータスをログ出力します．詳細調査時のみサービス環境変数 `REALTIME_LOG_UPSTREAM_ERRORS=1` を設定すると，上流のエラー本文の先頭最大1000文字を追加出力します．エラー本文に会話内容等が含まれる可能性があるため，通常は無効にしてください．
