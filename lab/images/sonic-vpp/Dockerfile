# mlab-sonic-vpp: docker-sonic-vpp plus the two image-level fixes it needs to run
# a BGP fabric at sonic-platform-vpp ba7ae9b / sonic-buildimage a6e63eae4.
# Built (cached, so normally a no-op) by `mlab deploy --platform vpp`.
#
# BASE and FRR_TEMPLATES are pinned tags of images built from the same
# sonic-buildimage commit (build/sonic/PINNED records both tags and image IDs).
ARG BASE=docker-sonic-vpp:a6e63eae4-ba7ae9b
ARG FRR_TEMPLATES=docker-sonic-vs:a6e63eae4
FROM ${FRR_TEMPLATES} AS frr
FROM ${BASE}

# 1. BGP templates, bgpd/ only. docker-sonic-vpp copies
#    platform/vpp/docker-sonic-vpp/frr/frr, a stale fork of
#    dockers/docker-fpm-frr/frr, while its bgpcfgd is built from the pin.
#    bgpcfgd then dies at start loading templates the fork lacks
#    (bgpd/wcmp/bgpd.wcmp.conf.j2 first; also idf_isolate, radian,
#    suppress_prefix, dynamic update/delete, internal additional_loopbacks), so
#    no BGP neighbor is ever configured. bgpd/ is replaced with the pin's own, as
#    in docker-sonic-vs and docker-fpm-frr.
#
#    The rest of the fork is NOT replaced, so it still differs from the pin:
#    zebra/zebra.conf.j2 (rendered by start.sh into /etc/frr/zebra.conf; the fork
#    lacks `zebra nexthop kernel enable`, the `nexthop_group` FPM option and
#    `zebra nexthop-group keep 1`), zebra/zebra.interfaces.conf.j2,
#    frr.conf.j2 (unused: start.sh deletes frr.conf, separate daemon configs),
#    common/daemons.common.conf.j2, isolate.j2, unisolate.j2. Left as is
#    because the fabric passes with them and changing zebra's nexthop handling
#    is not needed here; revisit if zebra/FPM behaviour matters (semantic
#    adaptor). supervisord/* and init_cfg.json.j2 are platform files and
#    differ by design.
RUN rm -rf /usr/share/sonic/templates/bgpd
COPY --from=frr /usr/share/sonic/templates/bgpd/ /usr/share/sonic/templates/bgpd/

# 2. VPP plugins. vpp_init.sh renders VPP's startup.conf from this template, which
#    disables every plugin by default and does not enable policer or sflow (the
#    VM image's docker-syncd-vpp template enables both). saivpp asserts both APIs
#    exist (SaiVppXlate.c get_base_msg_id), so syncd aborts at switch create
#    ("plugin 'policer_...' not registered") and orchagent dies after it.
RUN sed -i 's|^\(\s*plugin default { disable }\)$|\1\n\tplugin policer_plugin.so { enable }\n\tplugin sflow_plugin.so { enable }|' \
        /etc/vpp/startup.conf.tmpl \
 && grep -q '^\s*plugin policer_plugin.so { enable }' /etc/vpp/startup.conf.tmpl \
 && grep -q '^\s*plugin sflow_plugin.so { enable }' /etc/vpp/startup.conf.tmpl \
 && test -f /usr/share/sonic/templates/bgpd/wcmp/bgpd.wcmp.conf.j2

# 3. poll-sleep-usec anchor. VPP's main loop busy-polls (~80 % of a core per idle
#    switch). `mlab` sets MLAB_VPP_POLL_SLEEP_USEC at run time and the gated
#    entrypoint (mlab/runtime/vpp.py) inserts `poll-sleep-usec <n>` after this
#    line of the unix { } section; unset means no line (stock). Fail the build if
#    the template no longer has the anchor.
RUN grep -q '^  nodaemon$' /etc/vpp/startup.conf.tmpl
