permissionset 50001 "IM Planning Read"
{
    Assignable = true;
    Caption = 'IM Planning Read';

    Permissions =
        tabledata Item = R,
        tabledata Vendor = R,
        tabledata "Item Vendor" = R,
        tabledata "General Ledger Setup" = R,
        page "IM Item Planning API" = X;
}
