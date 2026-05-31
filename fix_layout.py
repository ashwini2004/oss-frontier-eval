import sys

with open('h:/ollive.ai/app/ui.py', 'r', encoding='utf-8') as f:
    lines = f.readlines()

new_lines = []
for i, line in enumerate(lines):
    if 579 <= i <= 614:
        # We will manually construct these lines
        continue
    # Dashboard, eval, about tabs
    elif 653 <= i <= 771:
        # They are at 20 spaces, we need to unindent by 8 spaces
        if line.startswith('        '):
            new_lines.append(line[8:])
        else:
            new_lines.append(line)
    else:
        new_lines.append(line)

replacement = '''        with gr.Tabs():
            # ==================== CHAT TAB ====================
            with gr.Tab("✨ Chat", id="chat_tab"):
                with gr.Row():
                    # ==================== CHAT SIDEBAR ====================
                    with gr.Column(scale=1, elem_classes="sidebar-panel"):
                        model_selector = gr.Radio(
                            choices=[
                                "🟢 OSS - qwen2.5-3B",
                                "🔵 Frontier - GPT-5-mini",
                            ],
                            value="🟢 OSS - qwen2.5-3B",
                            label="Select Assistant Model",
                            interactive=True,
                        )
                        guardrails_toggle = gr.Checkbox(
                            value=True,
                            label="🛡️ Enable Safety Guardrails",
                        )
                        reset_btn = gr.Button("🔄 New Session", variant="secondary", size="sm")
                        
                        gr.Markdown("---")
                        gr.Markdown("🕒 **Recent Sessions (Max 10)**", elem_classes="recent-sessions-label")
                        recent_sessions_html = gr.HTML(value=get_recent_sessions_html(), elem_classes="recent-sessions-html")
                        
                        # Hidden elements for JS-to-Python bridging
                        hidden_session_id = gr.Textbox(elem_id="hidden_session_id", visible=False)
                        hidden_load_btn = gr.Button("Load", elem_id="hidden_load_btn", visible=False)

                    # ==================== MAIN CONTENT AREA ====================
                    with gr.Column(scale=3):
                        chatbot = gr.Chatbot(
                            label="Conversation",
                            height=450,
                        )
'''

new_lines.insert(579, replacement)

with open('h:/ollive.ai/app/ui.py', 'w', encoding='utf-8') as f:
    f.writelines(new_lines)
