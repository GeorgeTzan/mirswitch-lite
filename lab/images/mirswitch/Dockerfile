# mlab-mirswitch: one SONiC-VPP image carrying every MirLab platform's device dir and BSP
# (NSDI '26 MirSwitch §3.4, Fig. 7c). At boot a fake ONIE step reads the switch's EEPROM
# and picks the platform; SONiC itself is not modified for that. The image also
# carries a patched SAI-VPP (section 6, the semantic adaptor).
#
# Build with build/sonic/build-mir.sh (patched SAI-VPP debs, then
# lab/images/mirswitch/build.sh): it builds the base mlab-sonic-vpp from
# lab/images/sonic-vpp (pinned BASE/FRR_TEMPLATES ARGs), then this file from a temporary
# context holding the mirswitch source tree, the pmon daemons copied from the pinned
# sonic-buildimage tree (src/sonic-platform-daemons) and debs/.
ARG BASE=mlab-sonic-vpp:latest
FROM ${BASE}

# 1. No platform in the image. The base sets PLATFORM=x86_64-kvm_x86_64-r0 and
#    HWSKU=Force10-S6000, and sonic_py_common.device_info.get_platform() prefers a
#    non-empty $PLATFORM over /host/machine.conf. Docker cannot unset an ENV, so they are
#    emptied: `docker exec` tools then read machine.conf (written by the ONIE step), and
#    mirsw-boot.sh exports the EEPROM's platform/hwsku to start_sonic.sh and supervisord.
ENV PLATFORM="" HWSKU=""

# 2. pmon daemons from the pinned build tree. pytest-runner is psud's and thermalctld's
#    setup_requires (not in the base image; downloaded from PyPI, pinned). --no-deps: their
#    runtime deps (sonic-py-common, sonic-platform-common, swsscommon) are in the image.
COPY pmon/ /tmp/mirsw-pmon/
RUN pip3 install --no-deps --no-build-isolation pytest-runner==6.0.1 \
 && pip3 install --no-deps --no-build-isolation \
        /tmp/mirsw-pmon/sonic-psud /tmp/mirsw-pmon/sonic-thermalctld \
        /tmp/mirsw-pmon/sonic-syseepromd /tmp/mirsw-pmon/sonic-xcvrd \
 && rm -rf /tmp/mirsw-pmon \
 && for d in psud thermalctld syseepromd xcvrd; do test -x /usr/local/bin/$d; done

# 3. mirswitch as a source tree on a .pth (the BSP sources under mirswitch/bsp/ are
#    templates, not packages), both BSPs assembled, both device dirs generated. The
#    ECMP hash sets (docs/ecmp-hash.md section 8) at the path SAI-VPP reads, checked
#    by the reference model's validator.
COPY mirswitch/ /usr/share/mirswitch/src/mirswitch/
RUN echo /usr/share/mirswitch/src > "$(python3 -c 'import site; print(site.getsitepackages()[0])')/mirswitch.pth" \
 && python3 -c "from mirswitch import bsp; from mirswitch.env.platforms import PLATFORMS; [bsp.assemble(n, f'/usr/share/mirswitch/bsp/{n}') for n in PLATFORMS]" \
 && python3 -m mirswitch.devicegen /usr/share/sonic/device \
 && mkdir -p /etc/mirswitch \
 && install -m 644 /usr/share/mirswitch/src/mirswitch/hwmodel/hash_sets.json /usr/share/mirswitch/hash-sets.json \
 && python3 -c "from mirswitch.hwmodel import ecmp; ecmp.load_sets('/usr/share/mirswitch/hash-sets.json')" \
 && ! python3 -c "import sonic_platform" 2>/dev/null

COPY mirsw-boot.sh /usr/share/mirswitch/mirsw-boot.sh
COPY mirsw-ifmap /usr/local/bin/mirsw-ifmap
# the semantic adaptor's TCAM size; `mlab sai <switch> capacity N` rewrites it.
COPY semantic.json /etc/mirswitch/semantic.json
COPY mirswitch.conf /etc/supervisor/conf.d/mirswitch.conf

# 4. start_sonic.sh (both the image's default entrypoint and mlab's gated copy of it):
#    a. the ONIE step first (after the gate, before anything reads $PLATFORM);
#    b. `ln -sfn`: the ONIE step already made /usr/share/sonic/platform, and plain
#       `ln -sf` would then create a link inside the device dir;
#    c. no port trimming: it deletes Ethernet<N..31> from platform.json/hwsku.json,
#       which assumes kvm's Ethernet0..31 names and would drop MirLab ports (and their
#       breakout modes) such as Ethernet8;
#    d. sonic_vpp_ifmap.ini by lanes (mirsw-ifmap) instead of by position.
#    The greps fail the build if start_sonic.sh no longer has the lines we patch.
RUN f=/usr/local/bin/start_sonic.sh \
 && sed -i '1a . /usr/share/mirswitch/mirsw-boot.sh  # mlab-mirswitch: ONIE step' $f \
 && sed -i 's|^ln -sf /usr/share/sonic/device/|ln -sfn /usr/share/sonic/device/|' $f \
 && sed -i 's|^MATCH_INTF=$(for idx in .*$|MATCH_INTF=""  # mlab-mirswitch: keep the platform'"'"'s own port list|' $f \
 && sed -i 's|^create_if_mapping$|/usr/local/bin/mirsw-ifmap \|\| exit 1|' $f \
 && test "$(sed -n 2p $f)" = '. /usr/share/mirswitch/mirsw-boot.sh  # mlab-mirswitch: ONIE step' \
 && test "$(grep -c '^ln -sfn /usr/share/sonic/device/' $f)" = 2 \
 && grep -q '^MATCH_INTF=""  # mlab-mirswitch' $f \
 && grep -q '^/usr/local/bin/mirsw-ifmap || exit 1$' $f \
 && ! grep -q '^create_if_mapping$' $f \
 && grep -q '^exec /usr/local/bin/supervisord$' $f

# 5. start.sh: same `ln -sfn`; start the platform daemons last, once redis and CONFIG_DB
#    are up.
RUN f=/usr/bin/start.sh \
 && sed -i 's|^ln -sf /usr/share/sonic/device/|ln -sfn /usr/share/sonic/device/|' $f \
 && test "$(grep -c '^ln -sfn /usr/share/sonic/device/' $f)" = 2 \
 && printf '\n# mlab-mirswitch: platform daemons (mirswitch.conf)\nsupervisorctl start psud thermalctld syseepromd xcvrd\n' >> $f \
 && tail -1 $f | grep -q '^supervisorctl start psud thermalctld syseepromd xcvrd$'

# 6. SAI-VPP (libsaivs) and its syncd rebuilt from the pinned src/sonic-sairedis plus
#    patches/sairedis/series, by build/sonic/build-mir.sh, which puts them in debs/. Same
#    package names and version as the base's, so dpkg replaces them in place. Last, so a
#    rebuilt deb only rebuilds this layer. BUILD-INFO records the source stamp and patches.
#    eVPP, VPP rebuilt from mir's copy of the platform's VPP source plus
#    patches/vpp/series (same packages and version as the base's, replaced in place).
#    VPP-BUILD-INFO records its source stamp and patches. VPP_INSTALL_SKIP_SYSCTL as in
#    docker-sonic-vpp's own Dockerfile (vpp's postinst runs `sysctl --system` otherwise,
#    which a docker build may not do); --force-confold keeps the base's config files.
COPY debs/ /tmp/mirsw-debs/
RUN cd /tmp/mirsw-debs \
 && VPP_INSTALL_SKIP_SYSCTL=1 dpkg -i --force-confold libvppinfra_*_amd64.deb vpp_*_amd64.deb vpp-plugin-core_*_amd64.deb vpp-plugin-dpdk_*_amd64.deb \
            libsaivs_1.0.0_amd64.deb syncd-vs_1.0.0_amd64.deb \
 && install -D -m 644 BUILD-INFO /usr/share/mirswitch/sairedis-build-info \
 && install -D -m 644 VPP-BUILD-INFO /usr/share/mirswitch/vpp-build-info \
 && cd / && rm -rf /tmp/mirsw-debs \
 && dpkg -s libsaivs syncd-vs libvppinfra vpp vpp-plugin-core vpp-plugin-dpdk \
    | grep -c '^Status: install ok installed$' | grep -qx 6 \
 && test -f /usr/share/vpp/api/core/mirsw_hash.api.json

LABEL org.mirswitch.image="mlab-mirswitch" org.mirswitch.platforms="x86_64-mirlab_alpha32-r0 x86_64-mirlab_beta16-r0"
