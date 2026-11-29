# check nsx tier0, tgw, vpc plancement
nsx tier0, tgw, vpc의 assign된 placement를 확인
nsx vpc의 edge node에 대한 relocation을 수행


```
root@dev01:/home/root/nsx-scripts# ./vpc_edge_map.py -k
NSX Manager FQDN: wd-nsx.vcf.local
User name [admin]:
Password:
  1) Default  (id: default)
  2) sjk-pjt  (id: sjk-pjt)
  3) wd-vks-org  (id: 65cded86-7e83-498a-868b-b50e4d8aae43)
Select numbers (e.g. 1,3) or 'all': 3
[*] wd-vks-org: 9 VPC(s)

(* = preferred Edge node in the Tier-0 locale service)

Project     VPC Name                      Transit GW               TGW Active Nodes  TGW Standby Nodes  Tier-0 GW  T0 Active Nodes  T0 Standby Nodes
------------------------------------------------------------------------------------------------------------------------------------------------------
wd-vks-org  default-wd-region             Default Transit Gateway  wd-edge02         wd-edge01          main-t0    wd-edge01*       wd-edge02
wd-vks-org  vpc-7ygn                      transit-gateway-ss27     wd-edge03         wd-edge04          sub-t0     wd-edge03*       wd-edge04
wd-vks-org  vpc-dsbq                      transit-gateway-ss27     wd-edge03         wd-edge04          sub-t0     wd-edge03*       wd-edge04
wd-vks-org  vpc-kdw-ns-frpu4m             Default Transit Gateway  wd-edge02         wd-edge01          main-t0    wd-edge01*       wd-edge02
wd-vks-org  vpc-ns-cis-dev-lipm8h         Default Transit Gateway  wd-edge02         wd-edge01          main-t0    wd-edge01*       wd-edge02
wd-vks-org  vpc-ns-multi-tgw-test-pd82k3  transit-gateway-ss27     wd-edge03         wd-edge04          sub-t0     wd-edge03*       wd-edge04
wd-vks-org  vpc-vjgw                      transit-gateway-ss27     wd-edge03         wd-edge04          sub-t0     wd-edge03*       wd-edge04
wd-vks-org  vpc-vvjh                      transit-gateway-ss27     wd-edge03         wd-edge04          sub-t0     wd-edge03*       wd-edge04
wd-vks-org  vpc-yb7c                      transit-gateway-ss27     wd-edge03         wd-edge04          sub-t0     wd-edge03*       wd-edge04

[+] 9 row(s) saved to vpc_edge_map_20261129_072138.csv
```
