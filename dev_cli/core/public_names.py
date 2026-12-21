"""Keeps teammates' names out of public text: the private roster's names and the check for them."""
import re

from dev_cli.core import dev_config
from dev_cli.core import terminal

def teammate_names():
    """Private roster names (the `ai.team` keys) that never appear in public text, minus `ai.publicNameExempt`."""
    ai_config = dev_config.load_config().get('ai') or {}
    exempt = {name.casefold() for name in ai_config.get('publicNameExempt') or []}
    return sorted(name.casefold() for name in ai_config.get('team') or {} if name.casefold() not in exempt)


def named_teammates(text, names):
    """Roster names in text as whole names: not inside another word, though `<name>_id` and `'\\t<name>'` count."""
    return sorted(name for name in names if re.search(
        rf'(?:(?<![a-z])|(?<=\\[nrt])){re.escape(name)}(?![a-z])', text or '', re.IGNORECASE))


def refuse_teammate_names(*texts):
    """Report and return True when public text names a teammate from the private roster."""
    found = named_teammates('\n'.join(text or '' for text in texts), teammate_names())
    if found:
        terminal.emit_error(f"Not sent: the text names teammates ({', '.join(found)}); "
                            "write 'the author', 'review' or 'I' instead")
    return bool(found)
