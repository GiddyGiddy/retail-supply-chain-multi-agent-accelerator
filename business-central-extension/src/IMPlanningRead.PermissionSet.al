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
        tabledata Customer = R,
        tabledata "Sales Comment Line" = R,
        tabledata "Price List Line" = R,
        tabledata "Purchase Price" = R,
        page "IM Item Planning API" = X,
        query "IM Location Stock API" = X,
        page "IM Stockkeeping Unit API" = X,
        query "IM Transfer Line API" = X,
        page "IM Transfer Route API" = X,
        page "IM Item Unit of Measure API" = X,
        page "IM Customer Priority API" = X,
        page "IM Sales Order Comment API" = X,
        page "IM Item Sales History API" = X,
        page "IM Item Vendor API" = X,
        page "IM Purchase Price API" = X;
}
