permissionset 50001 "IM Planning Read"
{
    Assignable = true;
    Caption = 'IM Planning Read';

    Permissions =
        tabledata Item = R,
        tabledata Vendor = R,
        tabledata "Item Vendor" = R,
        tabledata "General Ledger Setup" = R,
        tabledata "Item Ledger Entry" = R,
        tabledata Location = R,
        tabledata "Stockkeeping Unit" = R,
        tabledata "Transfer Line" = R,
        tabledata "Transfer Route" = R,
        tabledata "Shipping Agent Services" = R,
        tabledata "Item Unit of Measure" = R,
        page "IM Item Planning API" = X,
        query "IM Location Stock API" = X,
        page "IM Stockkeeping Unit API" = X,
        query "IM Transfer Line API" = X,
        page "IM Transfer Route API" = X,
        page "IM Item Unit of Measure API" = X;
}
