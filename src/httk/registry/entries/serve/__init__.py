"""Register httk-serve's durable, non-OPTIMADE publication and agreement families."""

from httk.core import register_entry_family, register_entry_record

register_entry_family(
    name="dsp-publications",
    family="httk.serve.dsp.config:DspPublicationEntry",
)
register_entry_record(
    name="serve-dsp-publication",
    record="httk.serve.dsp.config:DspPublicationRecord",
    family="dsp-publications",
)
register_entry_family(
    name="dsp-agreements",
    family="httk.serve.dsp.agreements:DspAgreementEntry",
)
register_entry_record(
    name="serve-dsp-agreement",
    record="httk.serve.dsp.agreements:DspAgreementRecord",
    family="dsp-agreements",
)
