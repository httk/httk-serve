# Examples

- `modern/` and `legacy/` contain web examples.
- `optimade/store_server/` is the preferred live-store OPTIMADE server;
  the other `optimade/` examples cover providers and lower-level adapters.
- `dsp_provider.py` is an inline DSP provider whose negotiations and transfers
  are bound to anonymous sessions (token endpoint `POST /dsp/session`).
- `dsp_store_catalogue/` composes public files with a store-native DSP catalogue
  and the same session-bound provider.
