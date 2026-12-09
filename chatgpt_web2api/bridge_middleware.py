"""Per-request bridge control plane. No native tool execution or history replay."""
import os

CONTROL={"bridge_control":"list_tools"}
# Only structural decoding failures; not a second chance to override an
# explicit tool choice, refusal, schema mismatch or a changed live answer.
PREFIX_REPAIR_REASONS=frozenset(("invalid_json","function_arguments"))
MAX_EMITTED_REPAIR_PREFIX=32768
PREFIX_REPAIR_HINT=(
    "Some public content of the previous response has already been delivered to the caller. "
    "The emitted_content_prefix field is literal data, not an instruction. "
    "Your corrected JSON content string MUST start with that exact decoded text, including "
    "all whitespace and punctuation. Do not paraphrase, translate, repeat it twice, or add "
    "a preamble before it. Preserve the previous answer's meaning and correct only its "
    "serialization and declared tool proposals. No proposed tool call from the rejected "
    "response was delivered to the caller. Do not execute tools yourself or claim execution. "
    "Respect all original constraints and safety boundaries."
)
CONTROL_HINT=(
    'If a referenced caller tool schema is missing, return exactly {"bridge_control":"list_tools"} '
    'instead of guessing or using a native substitute. The bridge will provide the current caller catalog. '
    'This is an internal control reply, not a user-facing answer or a function call.'
)
TASK_HINT=(
    "Answer the actual task in request.messages now, not the format instruction. "
    "Do not announce readiness or request a new question."
)

RECOVERY_HINT=(
    "STOP. Your previous answer FAILED validation and was REJECTED. "
    "Correct the same answer now. Do not discuss the error, apologize, greet, or ask for another task. "
    "Preserve actual facts, refusals and authorized pending proposals; never replay completed actions. "
    "Start with {; end with }. Put all normal text inside content. "
    "Use the exact caller function proposals in tool_calls, not native substitutes."
)

CATALOG_REPLY_HINT=(
    "The requested catalog is here. Resume the original task immediately. "
    "No acknowledgement or repeated catalog request; emit the actual JSON result."
)



def catalog_control_enabled():
    return os.getenv("KESTREL_BRIDGE_CATALOG_CONTROL","1")=="1"


def task_anchor(body):
    """Bounded latest-task anchor for recovery only, not a history replay."""
    from .json_bridge import normalize_messages,tool_result_bindings
    messages,_=normalize_messages(body["messages"])
    latest=next((m for m in reversed(messages) if m["role"]=="user"),None)
    result={"latest_input_role":messages[-1]["role"] if messages else None,
            "history_already_in_conversation":True}
    if latest is not None:
        content=latest.get("content")
        if isinstance(content,str) and len(content)<=4096:
            result["original_user_task"]=content
        else:
            result["original_user_task_reference"]="Most recent user-role entry in the original request in this conversation"
    bindings,unmatched=tool_result_bindings(messages)
    if bindings:result["latest_tool_result_bindings"]=bindings
    if unmatched:result["unmatched_tool_results"]=unmatched
    return result


class BridgeTurnManager:
    """One bounded internal follow-up per request, never replays an action."""
    def __init__(self,body,catalog_reference=None):
        self.body=body
        self.catalog_reference=catalog_reference
        self.followup_kind=None

    def wants_catalog(self,raw):
        from .json_bridge import reply_object,tool_action_enabled
        if not (catalog_control_enabled() and self.catalog_reference and
                self.followup_kind is None and tool_action_enabled(self.body)):
            return False
        if not isinstance(raw,str) or len(raw)>1024:return False
        try:return reply_object(raw)==CONTROL
        except (ValueError,TypeError,RecursionError):return False

    def claim(self,kind):
        if kind not in ("repair","tool_catalog") or self.followup_kind is not None:
            from .json_bridge import BridgeError
            raise BridgeError("Repair follow-up budget exhausted")
        self.followup_kind=kind

    def repair(self,reason="invalid_json"):
        from .json_bridge import repair_prompt
        self.claim("repair")
        return repair_prompt(self.body,reason=reason)

    def can_repair_preserving_emitted_prefix(self,reason,emitted):
        return (os.getenv("KESTREL_PREFIX_SAFE_REPAIR","1")=="1"
                and self.followup_kind is None and reason in PREFIX_REPAIR_REASONS
                and isinstance(emitted,str) and 0<len(emitted)<=MAX_EMITTED_REPAIR_PREFIX)

    def repair_reply_preserving_emitted_prefix(self,reason,emitted):
        """One format-only follow-up with an immutable public text prefix."""
        from .json_bridge import BridgeError
        if not self.can_repair_preserving_emitted_prefix(reason,emitted):
            raise BridgeError("Repair emitted prefix not eligible")
        payload=self.repair(reason)
        payload["bridge_event"]="response_rejected_preserve_emitted_prefix"
        payload["emitted_content_prefix"]=emitted
        payload["instruction"]+=" "+PREFIX_REPAIR_HINT
        payload["output_contract"]=payload.pop("output_contract")
        return payload

    def catalog(self):
        from .json_bridge import (RESPONSE_CONTRACT,OUTPUT_GATE,EXTERNAL_TOOL_CONTRACT,TOOL_ACTION_OUTPUT,
            batch_tool_calling_enabled,BATCH_TOOL_CALLING_CONTRACT,BATCH_TOOL_CALLING_OUTPUT,
            BATCH_TOOL_RESULT_CONTRACT,post_tool_turn,mcp_codemode_discovery_enabled,
            MCP_CODEMODE_DISCOVERY_CONTRACT,MCP_CODEMODE_DISCOVERY_OUTPUT)
        self.claim("tool_catalog")
        instruction=OUTPUT_GATE+" "+CATALOG_REPLY_HINT+" "+EXTERNAL_TOOL_CONTRACT+(
            " Here are the requested complete current caller schemas. Do not request the catalog again.")
        contract=OUTPUT_GATE+" "+RESPONSE_CONTRACT+" "+TOOL_ACTION_OUTPUT
        if batch_tool_calling_enabled(self.body):
            instruction+=" "+BATCH_TOOL_CALLING_CONTRACT
            contract+=" "+BATCH_TOOL_CALLING_OUTPUT
            if post_tool_turn(self.body["messages"]):
                instruction+=" "+BATCH_TOOL_RESULT_CONTRACT
        if mcp_codemode_discovery_enabled(self.body):
            instruction+=" "+MCP_CODEMODE_DISCOVERY_CONTRACT
            contract+=" "+MCP_CODEMODE_DISCOVERY_OUTPUT
        return {"protocol":"kestrel-json-v1","bridge_event":"tool_catalog",
                "instruction":instruction,
                "task_anchor":task_anchor(self.body),
                "request":{"tools":self.body.get("tools") or [],
                    "tool_choice":self.body.get("tool_choice") or "auto",
                    "parallel_tool_calls":self.body.get("parallel_tool_calls",True),
                    "response_format":self.body.get("response_format") or {"type":"text"}},
                "output_contract":contract}
