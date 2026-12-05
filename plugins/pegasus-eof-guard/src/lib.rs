//! The decision of the Pegasus EOF guard, kept free of Zellij types so it is
//! unit-tested on the host target.
//!
//! Ctrl+D reaches the focused pane as usual, except when it would end the last
//! terminal pane of the session: then the client detaches and the session, with
//! whatever runs in it, stays alive.

/// Name of the pipe message the `Ctrl d` keybinding sends to the plugin.
pub const GUARDED_EOF_MESSAGE: &str = "guarded_eof";

/// End of transmission, the byte a terminal sends for Ctrl+D.
pub const EOF_BYTE: u8 = 4;

/// What the plugin does with one guarded Ctrl+D.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum EofAction {
    /// Write [`EOF_BYTE`] to the focused pane.
    ForwardEof,
    /// Detach the client and leave the session running.
    Detach,
}

/// The two facts about a pane that decide whether it counts as a live terminal.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct PaneKind {
    pub is_plugin: bool,
    pub exited: bool,
}

/// Counts the panes that are neither plugins nor exited, across every tab.
pub fn count_terminal_panes(panes: impl IntoIterator<Item = PaneKind>) -> usize {
    panes
        .into_iter()
        .filter(|pane| !pane.is_plugin && !pane.exited)
        .count()
}

/// Decides from the last known number of terminal panes in the session.
///
/// `None` means no pane update has arrived yet. It detaches: a needless detach
/// costs one re-attach, a needless Ctrl+D on the last pane ends the session.
pub fn decide(terminal_panes: Option<usize>) -> EofAction {
    match terminal_panes {
        Some(count) if count > 1 => EofAction::ForwardEof,
        _ => EofAction::Detach,
    }
}

/// Returns the action for a pipe message, or `None` when the message is not ours.
pub fn action_for_message(name: &str, terminal_panes: Option<usize>) -> Option<EofAction> {
    (name == GUARDED_EOF_MESSAGE).then(|| decide(terminal_panes))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn terminal() -> PaneKind {
        PaneKind { is_plugin: false, exited: false }
    }

    fn plugin() -> PaneKind {
        PaneKind { is_plugin: true, exited: false }
    }

    fn exited_terminal() -> PaneKind {
        PaneKind { is_plugin: false, exited: true }
    }

    #[test]
    fn more_than_one_terminal_pane_decides_forward_eof() {
        assert_eq!(decide(Some(2)), EofAction::ForwardEof);
        assert_eq!(decide(Some(7)), EofAction::ForwardEof);
    }

    #[test]
    fn exactly_one_terminal_pane_decides_detach() {
        assert_eq!(decide(Some(1)), EofAction::Detach);
    }

    #[test]
    fn an_unknown_pane_count_detaches() {
        assert_eq!(decide(None), EofAction::Detach);
    }

    #[test]
    fn no_terminal_pane_detaches() {
        assert_eq!(decide(Some(0)), EofAction::Detach);
    }

    #[test]
    fn counting_skips_plugin_panes_and_exited_panes() {
        let panes = [terminal(), plugin(), exited_terminal(), terminal(), plugin()];
        assert_eq!(count_terminal_panes(panes), 2);
    }

    #[test]
    fn counting_an_empty_session_gives_zero() {
        assert_eq!(count_terminal_panes([]), 0);
    }

    #[test]
    fn a_session_with_one_shell_and_only_plugin_or_exited_neighbours_detaches() {
        let count = count_terminal_panes([plugin(), terminal(), exited_terminal()]);
        assert_eq!(decide(Some(count)), EofAction::Detach);
    }

    #[test]
    fn only_the_guarded_eof_message_triggers_an_action() {
        assert_eq!(action_for_message("guarded_eof", Some(3)), Some(EofAction::ForwardEof));
        assert_eq!(action_for_message("guarded_eof", Some(1)), Some(EofAction::Detach));
        assert_eq!(action_for_message("guarded_eof", None), Some(EofAction::Detach));
        assert_eq!(action_for_message("something_else", Some(3)), None);
        assert_eq!(action_for_message("", None), None);
    }

    #[test]
    fn the_forwarded_byte_is_the_control_code_of_the_letter_d() {
        // A terminal sends Ctrl+letter as the letter with its three high bits
        // cleared, so the byte is derived here instead of repeated.
        assert_eq!(EOF_BYTE, b'd' & 0x1f);
        assert_eq!(EOF_BYTE, b'D' & 0x1f);
    }
}
