permissionset 50000 "ASN Allocation Read"
{
    Assignable = true;
    Caption = 'ASN Allocation Read';

    Permissions =
        tabledata "ASN Shipment Allocation" = R,
        table "ASN Shipment Allocation" = X,
        page "ASN Shipment Allocation API" = X;
}
