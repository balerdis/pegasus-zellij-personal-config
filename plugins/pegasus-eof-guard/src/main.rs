//! Zellij glue of the Pegasus EOF guard. The decision lives in the library crate,
//! which is unit-tested on the host target; everything here needs the Zellij
//! plugin host and is compiled for wasm only.

#[cfg(target_family = "wasm")]
use pegasus_eof_guard::{action_for_message, count_terminal_panes, EofAction, PaneKind, EOF_BYTE};
#[cfg(target_family = "wasm")]
use zellij_tile::prelude::*;

#[cfg(target_family = "wasm")]
#[derive(Default)]
struct PegasusEofGuard {
    /// Terminal panes in the whole session; `None` until the first pane update.
    terminal_panes: Option<usize>,
}

#[cfg(target_family = "wasm")]
register_plugin!(PegasusEofGuard);

#[cfg(target_family = "wasm")]
impl ZellijPlugin for PegasusEofGuard {
    fn load(&mut self, _configuration: std::collections::BTreeMap<String, String>) {
        // Subscribe before requesting permissions, so the pane update Zellij queued
        // while the plugin was loading is not dropped.
        //
        // Without the three permissions in Zellij's permission cache the request
        // below is answered by a prompt, observed on Zellij 0.46.1: loaded from
        // load_plugins, a focused floating pane with the prompt opens at session
        // start, and until it is answered Ctrl+D does nothing at all, neither an
        // end-of-file for the shell nor a detach. The permissions are therefore
        // granted, with scripts/grant-pegasus-eof-guard-permission.py, before the
        // configuration that binds the key is activated.
        subscribe(&[EventType::PaneUpdate, EventType::PermissionRequestResult]);
        request_permission(&[
            PermissionType::ReadApplicationState,
            PermissionType::ChangeApplicationState,
            PermissionType::WriteToStdin,
        ]);
    }

    fn update(&mut self, event: Event) -> bool {
        // In a session opened before the key was bound, the first Ctrl+D makes
        // Zellij launch this plugin in a tiled pane of its own. It has nothing
        // to show, so it takes itself off the screen and keeps running.
        if let Event::PermissionRequestResult(PermissionStatus::Granted) = event {
            hide_self();
        }
        if let Event::PaneUpdate(manifest) = event {
            let panes = manifest.panes.values().flatten().map(|pane| PaneKind {
                is_plugin: pane.is_plugin,
                exited: pane.exited,
            });
            self.terminal_panes = Some(count_terminal_panes(panes));
        }
        false
    }

    fn pipe(&mut self, pipe_message: PipeMessage) -> bool {
        hide_self();
        match action_for_message(&pipe_message.name, self.terminal_panes) {
            Some(EofAction::ForwardEof) => write(vec![EOF_BYTE]),
            Some(EofAction::Detach) => detach(),
            None => {}
        }
        false
    }
}

/// The host target builds this crate only to run the library's unit tests.
#[cfg(not(target_family = "wasm"))]
fn main() {}
