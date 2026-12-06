import sys
import json
import time
import re
import string
import os

import openai

from base import MMDAgentEXLabel
from logger import logger

def load_prompt(prompt_name):
    #指定された名前のプロンプトファイルを読み込む
    PROMPT_DIR = "../LLM_prompts"  # プロンプトが格納されているディレクトリ
    file_path = os.path.join(PROMPT_DIR, f"{prompt_name}.txt")

    try:
        with open(file_path, 'r', encoding='utf-8') as f:
            prompt_content = f.read()
        logger.info(f"プロンプト '{file_path}' を正常に読み込みました。")
        return prompt_content
    except FileNotFoundError:
        logger.info(f"error: プロンプトファイル '{file_path}' が見つかりません。")
        return None
    except Exception as e:
        logger.info(f"error: プロンプトファイル読み込み中に問題が発生しました: {e}")
        return None

class ResponseGenerator:
    def __init__(self, config, dialogue_history, query, client, model_name):
        # 生成中の応答を保持・パースする変数
        self.full_raw_text = ''
        self.response_fragment = ''
        self.punctuation_pattern = re.compile(r'[、。！？\n,.，．!?]')
        self.start_tag_pattern = re.compile(r'[<＜]')
        self.end_tag_pattern = re.compile(r'[>＞]')
    
        self.in_metadata = False

        self.is_first_token = True

        logger.info(f'Call ChatGPT: {query=}')

        # ストリーミングリクエストの開始
        self.stream = client.responses.create(
            model = model_name,
            input = dialogue_history,
            stream=True,
            store=False
        )
    
    # Dialogueのsend_response関数で呼び出され，応答の断片を順次返す
    def __next__(self):
        # 引数（例: '1_喜び,6_会釈'）をパースして，expressionとactionを取得
        def _parse_split(split):
            expression = MMDAgentEXLabel.id2expression[0]
            action = MMDAgentEXLabel.id2action[0]

            # expression/actionを取得
            if "," in split:
                expression, action = split.split(",", 1)

                expression = expression.split("_")[0]
                expression = int(expression) if expression.isdigit() else 0
                expression = MMDAgentEXLabel.id2expression[expression]

                action = action.split("_")[0]
                action = int(action) if action.isdigit() else 0
                action = MMDAgentEXLabel.id2action[action]

            return {
                "expression": expression,
                "action": action
            }
        
        while True:
            # Responses APIから次のイベントを取得
            try:
                event = next(self.stream)
            except StopIteration:
                break

            if event.type == "response.output_text.delta":
                new_token = event.delta

            elif event.type == "response.failed":
                logger.error(f'Responses API failed: {event}')
                raise RuntimeError(f'Responses API failed: {event}')

            elif event.type == "response.incomplete":
                logger.warning(f'Responses API incomplete: {event}')
                raise RuntimeError(f'Responses API incomplete: {event}')

            elif event.type == "error":
                logger.error(f'Responses API stream error: {event}')
                raise RuntimeError(f'Responses API stream error: {event}')

            else:
                # テキスト生成以外のイベントは読み飛ばす
                continue
            if new_token:

                if self.is_first_token:
                    logger.info('初めのテキストを受信')
                    self.is_first_token = False

                self.response_fragment += new_token
                self.full_raw_text += new_token

                logger.info(f'self.response_fragment: {self.response_fragment}, new_token: {new_token=}')                
                while self.response_fragment:
                    if self.in_metadata:
                        end_match = self.end_tag_pattern.search(self.response_fragment)
                        if end_match:
                            parts = self.end_tag_pattern.split(self.response_fragment, 1)
                            self.response_fragment = parts[1].lstrip()
                            self.in_metadata = False
                            return _parse_split(parts[0])
                        else:
                            break
                    
                    else:
                        tag_match = self.start_tag_pattern.search(self.response_fragment)
                        punct_match = self.punctuation_pattern.search(self.response_fragment)

                        if tag_match and (not punct_match or tag_match.start() < punct_match.start()):
                            parts = self.start_tag_pattern.split(self.response_fragment, 1)
                            self.response_fragment = parts[1]
                            self.in_metadata = True

                            phrase = parts[0].strip()
                            if phrase:
                                return {"phrase": phrase}
                            
                            continue

                        elif punct_match:
                            parts = self.response_fragment.split(punct_match.group(0), 1)
                            self.response_fragment = parts[1]

                            phrase = parts[0].strip()
                            if phrase:
                                return {"phrase": phrase + punct_match.group(0)}

                            continue
                        else:
                            # 区切り文字無しのため次のトークンを待つ
                            break

        # ストリームの最後に残った断片を返す
        if self.response_fragment:
            fragment_to_return = self.response_fragment
            self.response_fragment = ""
            if not self.in_metadata and fragment_to_return.strip():
                 return {"phrase": fragment_to_return}

        raise StopIteration
   
    # ResponseGeneratorをイテレータ化
    def __iter__(self):
        return self

class ResponseChatGPT():
    def __init__(self, config, system_prompt):
        self.config = config
        self.system_prompt = system_prompt

        self.dialogue_history = [{"role": "system", "content": self.system_prompt}]

        # 設定の読み込み
        self.client = openai.OpenAI(
            api_key=config['ChatGPT']['api_key']
        )
        self.model_name = "gpt-6.2-sol"

        # 入力されたユーザ発話に関する情報を保持する変数
        self.user_utterance = ''
        self.response = ''
        self.last_asr_iu_id = ''
        self.asr_time = 0.0

    def warmup(self):
        """
        起動時に1回だけ、system promptのみで最小生成を行いモデルをwarmupする。
        """
        try:
            messages = [{"role": "system", "content": self.system_prompt}]

            stream = self.client.responses.create(
                model=self.model_name,
                input=messages,
                stream=True,
                max_output_tokens=16,
                store=False
            )

            # 1チャンクでも受け取ればウォームアップ完了扱い
            with stream:
                for event in stream:
                    if event.type == "response.output_text.delta" and event.delta:
                        break

            logger.info("LLM warmup done.")
        except Exception as e:
            logger.info(f"LLM warmup failed: {e}")

    # ChatGPTの呼び出しを開始
    def run(self, asr_timestamp, user_utterance, last_asr_iu_id, parent_llm_buffer):
        self.user_utterance = user_utterance
        self.last_asr_iu_id = last_asr_iu_id
        self.asr_time = asr_timestamp

        if user_utterance:
            # 対話履歴に追加
            self.dialogue_history.append({"role": "user", "content": user_utterance})

        # Generaterを対話履歴で初期化
        self.response = ResponseGenerator(
            self.config,
            self.dialogue_history,
            user_utterance,
            client=self.client,
            model_name=self.model_name
        )
        parent_llm_buffer.put(self)

    def add_assistant_response(self, full_response):
        # メタデータ（<...>）を除外して履歴に追加
        cleaned_response = re.sub(r'<[^>]*>', '', full_response)
        if cleaned_response:
             self.dialogue_history.append({"role": "assistant", "content": full_response})

import threading
import queue
import yaml

 # YAML形式の設定ファイル読み込み関数
def load_config(config_filename):
    with open(config_filename, encoding='utf-8') as f:
        config = yaml.safe_load(f)
    return config

if __name__ == "__main__":
    # test
    openai.api_key = ''    
    config = load_config('../config/config.yaml')

    asr_timestamp = time.time()
    query = 'そうですか、作業療法はリハビリの一種です。'
    dialogue_history = [
        {'role': 'user', 'content': "こんにちは"},
        {'role': 'assistant', 'content': "こんにちは。/0_平静,2_うなずく"},
        {'role': 'user', 'content': "本日は作業療法を行います。作業療法について何かご存知ですか？"},
        {'role': 'assistant', 'content': "いいえ、あまりよく知りません。/4_考え中,3_首をかしげる"},
    ]
    llm_buffer = queue.Queue()
    llm = ResponseChatGPT(config, None)
    t = threading.Thread(
        target=llm.run,
        args=(time.time(),
                query,
                None,
                llm_buffer)
    )
    t.start()
    for part in llm_buffer.get().response:
        print(part)
    time.sleep(0.5)
